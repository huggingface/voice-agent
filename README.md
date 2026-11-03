# voice-agent

A local voice agent that starts and looks after coding agents (Claude Code, Codex, OpenCode).
You talk to a small pixel mascot on your desktop. It starts a coding job, answers "how is it going?"
while the job runs, passes on follow-ups, and tells you when the job is done, with a link in its bubble.

Status: work in progress. Design notes: one voice conversation stays open, coding jobs run in the background,
and a finished job wakes the conversation.

## Run

```sh
uv sync
export HF_TOKEN=hf_...                     # or run `hf auth login` once; the load balancer checks it
export HF_VOICE_URL=https://<hosted HF-voice load balancer>   # ask in #voice-agent
uv run voice-agent
```

The app asks the load balancer for a session (`POST /session`, waiting in its queue if it's full) and
connects to the compute URL it returns. A `ws://…/v1/realtime` URL (e.g. a local `speech-to-speech serve`)
is dialled directly. The window opens in the bottom right of the main screen; drag it anywhere. `--size 1.5` (or `0.7`) scales the
mascot and its window. `--no-window` opens the face in your browser instead of the floating window.
Audio is PCM16 mono at 24 kHz (`--rate`). Echo cancellation (speech-to-speech's, vendored in `vendor/`) is on by default, so
speakers work without the agent hearing itself; `--no-echo-cancellation` turns it off.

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
`send_followup(text, job_id?)`, `stop_agent(job_id?)`, `display(text, links?)`, `open_artifact(target)`.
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
