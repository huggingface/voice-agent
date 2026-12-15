# voice-agent

![voice-agent on the desktop](https://raw.githubusercontent.com/huggingface/voice-agent/2b603f393d62358f2635b00c10ff6a963926c4fe/hero.png)

A local voice agent that starts and looks after coding agents (**Claude Code**, **Codex**, **OpenCode**, and **Hermes**).
Talk to a small pixel mascot on your desktop: it launches coding jobs in the background, answers *"how is it going?"* while they run, lets you steer or inspect their live terminal, and tells you when they finish.

## Quickstart

You need [uv](https://docs.astral.sh/uv/), a Hugging Face account, and at least one coding CLI installed and signed in (such as Claude Code or Codex).

```sh
uvx hf auth login        # once
uvx hf-voice-agent
```

For the hosted service, a missing login stops startup with the sign-in command. If the
server rejects your credentials or access, voice pauses and shows the error; coding
jobs keep running. Fix your login, then click the mascot to retry. If `HF_TOKEN` is
set, it overrides the saved login: update or unset it and restart. Custom endpoints
that allow anonymous access do not require an HF login. Saved HF tokens are only
sent to secure `*.endpoints.huggingface.cloud` endpoints. To authenticate a custom
endpoint explicitly, set `HF_TOKEN` to the bearer token that endpoint expects.

To install [`hf-voice-agent`](https://pypi.org/project/hf-voice-agent/) permanently:

```sh
uv tool install hf-voice-agent   # or: pip install hf-voice-agent
hf-voice-agent                   # or: voice-agent
```

To run from a git checkout:

```sh
git clone https://github.com/huggingface/voice-agent && cd voice-agent
uv run voice-agent
```

The mascot appears in the bottom-right corner of your screen (on macOS, grant microphone access to your terminal on first run). Try saying:

- *"Claude Code, make me a personal website"* — starts a background coding job and morphs into the coding agent's mascot while it works.
- *"How is it going?"* or *"Show me the terminal"* — checks progress or opens a read-only live console next to the mascot.
- *"Use a dark theme instead"* — steers a running job mid-turn (or queues a follow-up for the next turn).
- *"Make me a red alert tool in the style of the celebration tool"* — builds a new voice tool in `~/.local/share/voice-agent/tools/` and loads it as soon as the job finishes.

## Voice Team demo

Run `uv run python -m voice_agent.team` from a checkout and open [the team map](http://127.0.0.1:8787). Create a hierarchy by voice, pick a model for each agent, and switch between their conversations. See [setup, sample commands and limitations](docs/voice-team.md).

## Features & Controls

- **Auto-mode coding jobs:** Claude Code, Codex, and OpenCode run with automatic permission review inside the job workspace (`~/.local/share/voice-agent/workspaces/`). Permission requests show **Allow** / **Deny** buttons in the speech bubble; answer agent questions by voice. See [`docs/jobs.md`](docs/jobs.md).
- **Custom tools on the fly:** Ask the agent to create, update, or remove a tool. A coding job writes it following [`TOOLSKILL.md`](src/voice_agent/TOOLSKILL.md), and the voice agent can call it immediately once the job completes. Tools run locally without a sandbox, so ask only for what you need. See [`docs/user-tools.md`](docs/user-tools.md).
- **Type, drop files, or interrupt:**
  - Start typing anywhere on the mascot to open a text bubble (`Enter` sends, `Shift+Enter` adds a line, `Esc` closes).
  - Drag and drop files onto the mascot to attach them to your next instruction.
  - Speak over the agent to interrupt it; unheard words are crossed out in the bubble and conversation history.
  - Right-click the mascot (or press `Esc`) for **Pause**, **Show Terminal**, **Show History**, and **Quit** — or just ask by voice.
- **Codex & Claude desktop apps (macOS):** Pass `--codex-app` or `--claude-app` to route tasks into the native Codex or Claude desktop app, continue existing desktop chats, or ask *"What was I working on last night?"* for a voice briefing of recent chats and PR checks. Open the target app first; new Claude tasks open as drafts, so click **Send** in Claude. Approvals and stopping submitted Claude work stay in Claude. These integrations use private app interfaces and can break after an app update; see [`docs/jobs.md`](docs/jobs.md).

## Options

| Flag | Description |
|---|---|
| `--mascot {hug,mumble,pip,hoot}` | Pick the default mascot (`hug` by default). |
| `--size FLOAT` | Scale the mascot window (e.g. `1.5` or `0.7`). |
| `--keyboard` | Show a small keyboard button under the mascot for click-to-type. |
| `--codex-app` / `--claude-app` | Connect to the macOS Codex or Claude desktop app (experimental; open the app first). |
| `--no-window` | Open the mascot in your default browser instead of a native frameless window. |
| `--no-echo-cancellation` | Disable WebRTC acoustic echo cancellation (useful when wearing headphones). |
| `--url URL` | Override the hosted HF-voice endpoint (or set `$HF_VOICE_URL`). |

## Repository Layout

| Path | Description |
|---|---|
| `src/voice_agent/app.py` | Entry point wiring the voice session, tools, job manager, and desktop window. |
| `src/voice_agent/realtime.py` | Client for the OpenAI-Realtime-compatible HF-voice endpoint (24 kHz PCM16 mono). |
| `src/voice_agent/audio.py` | Microphone and speaker I/O (`sounddevice`) with vendored WebRTC echo cancellation (`vendor/`). |
| `src/voice_agent/tools.py` | Built-in voice tools (`start_agent`, `get_status`, `steer_agent`, `queue_followup`, `stop_agent`, `display`, `open_artifact`, `show_terminal`, `show_history`, `pause_assistant`, `quit_assistant`, `celebrate`) and user tool loader. |
| `src/voice_agent/face_server.py`, `face/` | Local WebSocket UI rendering the pixel mascots, speech bubbles, history, and live console. |
| `src/voice_agent/jobs/` | Background job manager and adapters for Claude Code, Codex, OpenCode, Hermes, and desktop apps. |

## Development & Tests

```sh
uv run pytest
```

To include the browser UI checks with Playwright:

```sh
uv run --with playwright playwright install chromium
uv run --with playwright pytest
```
