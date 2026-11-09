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
Right-click the mascot (or press Esc) for Pause, Show History and Quit: paused, the mic and the voice session are off
while coding jobs keep working; click the mascot to wake it. Quit asks first if a job is still running. You can also
just ask: *"pause"*, *"quit"* or *"show me the history"* (the agent finishes speaking first). Show History opens
everything said this session, in the bubble style, for when a reply went by too fast.

Ask for new abilities: *"make me a tool that opens folders in Finder"*. A coding agent builds a small tool for
it (following [`TOOLSKILL.md`](src/voice_agent/TOOLSKILL.md)) in `~/.local/share/voice-agent/tools/`; when the
job is done, the agent can call it directly, in under a second. Ask the same way to change or delete a tool.
Tools run as you, without a sandbox, so ask only for what you need. Details: [`docs/user-tools.md`](docs/user-tools.md).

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

## Recording demos

A director, usually a Claude Code session following [`demos/DIRECTOR.md`](demos/DIRECTOR.md), can play
the user, so a demo runs the same way every take without anyone talking:

```sh
python3 scripts/demo/tts.py demos/pages.md       # render the script's lines with OmniVoice (needs $HF_TOKEN)
voice-agent --demo demos/out/pages-1             # mic off; /demo/* on the local port; timeline.jsonl in the folder
python3 scripts/demo/ctl.py say demos/pages.md "Which document do I have open?"   # speak, wait for the reply
uv run scripts/demo/trim.py demos/out/pages-1/timeline.jsonl recording.mov demo.mp4  # cut the pauses
```

The scripted voice plays through the speakers, so a screen recording with system audio picks it up, and goes
straight to the voice session as the microphone. `trim.py` finds the first line in the recording's
sound to line the timeline up with it, keeps every line and reply, and cuts the dead air (`--fast 8`
turns a job's quiet work into a time-lapse instead). See `src/voice_agent/demo.py` for the API.

## Layout

| Path | What |
|---|---|
| `src/voice_agent/app.py` | entry point: wires the voice session, tools, jobs and face together |
| `src/voice_agent/realtime.py` | client for the OpenAI-Realtime-compatible HF-voice endpoint |
| `src/voice_agent/audio.py` | microphone and speaker (PCM16, sounddevice) with speech-to-speech's echo canceller (`vendor/`) |
| `src/voice_agent/tools.py` | tool registry the voice model calls, and the user's own tools (read, record, run) |
| `src/voice_agent/face_server.py`, `face/` | local page with the mascot and bubble, fed over a websocket |
| `src/voice_agent/jobs/` | session manager and coding-agent adapters (separate PR) |
| `src/voice_agent/demo.py`, `scripts/demo/`, `demos/` | demo mode: a director speaks for the user; render, remote and trim scripts |

## Contracts

**Tools** (all return at once): `start_agent(agent, task, cwd?)`, `get_status(job_id?)`,
`steer_agent(text, job_id?)`, `queue_followup(text, job_id?)`, `stop_agent(job_id?)`, `display(text, links?)`, `open_artifact(target)`,
`show_terminal(job_id?)`, `show_history()`, `pause_assistant()`, `quit_assistant()`.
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
