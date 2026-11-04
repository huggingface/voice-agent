# voice-agent

A local voice agent that starts and looks after coding agents (Claude Code, Codex, OpenCode).
You talk to a small pixel mascot on your desktop. It starts a coding job, answers "how is it going?"
while the job runs, passes on follow-ups, and tells you when the job is done, with a link in its bubble.

One voice conversation stays open; coding jobs run in the background, and a finished job wakes the conversation.

## Run

You need [uv](https://docs.astral.sh/uv/), a Hugging Face login, and Claude Code installed and signed in.

```sh
git clone https://github.com/huggingface/voice-agent && cd voice-agent
uvx hf auth login        # once
uv run voice-agent
```

The HF mascot appears in the bottom right. Say *"Claude Code, make me a personal website"*, ask
*"how is it going?"* while it works, and click **Allow** / **Deny** if it asks for permission.
It tells you when the job is done. On macOS, allow microphone access for your terminal the first time.

Coding agents start in auto mode: Claude Code uses native automatic permission review; Codex uses
automatic review with a workspace-write sandbox; OpenCode approves requests unless a rule denies them.
Questions and requests that still need your input appear in the bubble. Keep the coding CLIs up to date.

Drop files on the mascot to hand them over (then just say what to do with them). Type or paste anywhere on
the mascot to write instead of speaking; Enter sends, Shift+Enter adds a line, Esc closes.
Right-click the mascot (or press Esc) for Pause and Quit: paused, the mic and the voice session are off while
coding jobs keep working; click the mascot to wake it. Quit asks first if a job is still running.

Say **"show the terminal"** (or type it) to open an experimental live activity view for the current job
in your browser. It shows agent messages, tool calls and captured output; closing it leaves the job running.
It is read-only: give instructions through the voice agent. Earlier jobs may have only saved progress;
large entries and the displayed history are bounded. This is an activity log, not the coding CLI's interactive terminal.

Options: `--mascot pip` picks the mascot (`hug`, the default, `mumble`, `pip` or `hoot`);
`--size 1.5` (or `0.7`) scales it; `--keyboard` adds a small key to click for typing;
`--no-window` shows it in your browser instead;
`--no-echo-cancellation` if you use headphones; `--url` (or `$HF_VOICE_URL`) picks another endpoint.

<details><summary>How it connects</summary>

The app asks the hosted HF-voice load balancer for a session (`POST /session`, waiting in its queue if it's
full) and connects to the compute URL it returns. A `ws://…/v1/realtime` URL (e.g. a local
`speech-to-speech serve`) is dialled directly. Audio is PCM16 mono at 24 kHz. Echo cancellation is
speech-to-speech's (vendored in `vendor/`). Coding jobs live in `~/.local/share/voice-agent/workspaces/`.
</details>

## Layout

| Path | What |
|---|---|
| `src/voice_agent/app.py` | entry point: wires the voice session, tools, jobs and face together |
| `src/voice_agent/realtime.py` | client for the OpenAI-Realtime-compatible HF-voice endpoint |
| `src/voice_agent/audio.py` | microphone and speaker (PCM16, sounddevice) with speech-to-speech's echo canceller (`vendor/`) |
| `src/voice_agent/tools.py` | tool registry the voice model calls |
| `src/voice_agent/face_server.py`, `face/` | local page with the mascot and bubble, fed over a websocket |
| `src/voice_agent/jobs/` | session manager and coding-agent adapters (separate PR) |

## Contracts

**Tools** (all return at once): `start_agent(agent, task, cwd?)`, `get_status(job_id?)`,
`send_followup(text, job_id?)`, `stop_agent(job_id?)`, `show_terminal(job_id?)`, `display(text, links?)`, `open_artifact(target)`.
`job_id` defaults to the current job, so the model never has to invent one.

**Jobs** (`voice_agent.jobs.JobManager`): async `start_agent`, `get_status`, `send_followup`, `stop_agent`, and
`manager.events`, an `asyncio.Queue` of dicts `{type, job_id, agent, state, message}` with
`type` one of `job_started`, `job_progress`, `job_waiting`, `job_done`, `job_failed`.
`job_waiting`, `job_done` and `job_failed` are spoken once the user is not talking.

**Face** (websocket `/ws`): see the docstring in `face_server.py`.

## Test

```sh
uv run pytest
```
