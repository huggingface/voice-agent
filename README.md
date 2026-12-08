# voice-agent

A local voice agent that starts and looks after coding agents (Claude Code, Codex, OpenCode).
You talk to a small pixel mascot on your desktop. It starts a coding job, answers "how is it going?"
while the job runs, passes on follow-ups, and tells you when the job is done, with a link in its bubble.

One voice conversation stays open; coding jobs run in the background, and a finished job wakes the conversation.

## Run

You need [uv](https://docs.astral.sh/uv/), a Hugging Face login, and Claude Code installed and signed in.

```sh
uvx hf auth login        # once
uvx hf-voice-agent
```

`uvx` downloads the [`hf-voice-agent`](https://pypi.org/project/hf-voice-agent/) package and runs it in its
own environment. To keep it installed, use `uv tool install hf-voice-agent` or `pip install hf-voice-agent`,
then start it with `hf-voice-agent` (or `voice-agent`; both are the same command).

To run from a clone instead:

```sh
git clone https://github.com/huggingface/voice-agent && cd voice-agent
uv run voice-agent
```

The examples below use `uv run voice-agent` from a clone; with the package installed, replace that with
`hf-voice-agent`.

The HF mascot appears in the bottom right. Say *"Claude Code, make me a personal website"*, ask
*"how is it going?"* while it works, and click **Allow** / **Deny** if it asks for permission.
It tells you when the job is done. On macOS, allow microphone access for your terminal the first time.

Coding agents start in auto mode: Claude Code uses native automatic permission review; Codex uses
automatic review with a workspace-write sandbox; OpenCode approves requests unless a rule denies them.
Questions and requests that still need your input appear in the bubble. Keep the coding CLIs up to date.

To try **Codex in the desktop app** on macOS, open Codex and run:

```sh
uv run --frozen voice-agent --codex-app --keyboard
```

In this mode Codex is the default: say *"Create a small website"* and a new chat opens in the Codex app.
Voice follow-ups, progress, questions and stopping use that same chat. Approve permission requests in
Codex itself. Other coding agents remain available when you name them.

You can also ask *"What was I working on last night?"*, *"What needs my attention today?"* or
*"Find my speech-to-speech review chats."* The voice agent reads other local Codex chats, groups
related PR reviews, and suggests the next user step. Pick an item and ask it to show the PR, demo,
or original chat. It reads messages without resuming those chats or starting new work.

Opening a chat through voice also selects it for later instructions. Say *"Ask Codex to create a PR
for this work"* and the instruction goes to that same chat, with its history and working folder.
If it is still working, the instruction waits for its current turn to finish. Ask for a **separate
new task** when you want a new chat. Reading other chats for a briefing does not change the selected
target, and a failed continuation never falls back to creating a new chat.
Requests to steer Codex desktop work are queued for the next turn: its private steering route
cannot enforce the intended turn ID, so voice reports queued delivery.

Briefings inspect a bounded set of recent chats across projects. "Last night" means yesterday
18:00 through today 06:00 in your computer's timezone. The recap distinguishes activity in that
window from recent work needing attention. Live desktop status is used when available; saved
history alone can be stale. GitHub PR checks and reviews are refreshed with your signed-in `gh`
CLI, when installed. A reported finished demo or independent review remains a report from the
chat, and PRs are opened for you to inspect and decide what to do. Reading a briefing never merges
or restarts anything. Remote Codex hosts and ChatGPT chat history are not included.

Review lookups read saved history and probe live status in parallel. A brief live-status timeout
keeps unopened chats from delaying the recap; unavailable live state is still marked as such.
Before starting a briefing, the voice says *"Let me check your Codex chats and reviews."* while
the mascot shows that it is checking. This acknowledgement is spoken once even for multiple lookups;
the findings follow when the lookups finish.
Identical briefings share in-flight work and can reuse a successful result for five seconds.
Sending new work clears that cache. Reading an individual chat or inspecting a PR always refreshes
it. PR links appear in the bubble as soon as the briefing is ready, before the spoken summary.

To time a read-only lookup and the first voice response without opening the mascot or using the mic:

```sh
uv run --frozen python scripts/benchmark_review.py --voice --output /tmp/review-timing.json
```

Use `--project` to select a project or `--prompt` for a different read-only voice question. The report
contains timings and result sizes, not chat transcripts or credentials. Runtime logs also include
`tool_timing` entries for identifying slow requests.

This is experimental and uses the app's private, versioned local connection. A Codex update may require
an adapter update. The CLI creates the empty saved chat; all model turns and tools run in the desktop
app. Desktop-mode job history lives separately in `~/.local/share/voice-agent/codex-app/`.
Omit `--codex-app` to return to the usual behavior. Quit still stops the voice agent's own active jobs;
it leaves the Codex app and its other chats running.

To use **Claude Desktop's Code tab** on macOS instead, open Claude and run:

```sh
uv run --frozen voice-agent --claude-app --keyboard
```

Ask for a work briefing, find or open an existing Claude Code chat, then say *"Create a PR for
this work."* Follow-ups target the selected desktop chat, retaining its history and folder.
The lookup reads Claude's desktop session list, ordered by most recent activity across projects:
20 chats by default, up to 80 per page, with a cursor for older results. Briefings use the same
bounded recent-history lookup and GitHub verification as Codex. Chat and Cowork conversations,
remote sessions and CLI-only conversations are excluded.

You can enable **both apps** with `--codex-app --claude-app`. Briefings cover both by default;
name an app to restrict the lookup. Opening a chat selects it for subsequent work. Codex is
the default for separate new tasks when both flags are enabled.

Claude has a few differences: a **new task opens with its prompt filled in; click Send in Claude
to start it**. Existing-chat instructions use Claude's native cross-session messaging and may
need approval in Claude. Busy chats finish their current turn first. Voice confirms receipt
from the chat's transcript before reporting that the instruction started. If confirmation is
unavailable, check the chat before retrying. Voice Stop cancels its pending instructions and disconnects
monitoring. Work already submitted, permissions, questions and live steering are handled in Claude itself.
Any prefilled draft remains in Claude. Quitting voice also leaves Claude's submitted work running.

This adapter is experimental and uses Claude's private desktop metadata and local peer protocol;
app updates may require changes. A separate Claude CLI install is not needed. Job history is
stored in `~/.local/share/voice-agent/claude-app/`, or `desktop-apps/` when both apps are enabled.
The [Claude desktop documentation](https://code.claude.com/docs/en/desktop) describes its new-chat
links; [cross-session messaging](https://code.claude.com/docs/en/cross-session-messaging) describes
native delivery and approval behavior.

Drop files on the mascot to hand them over (then just say what to do with them). Type or paste anywhere on
the mascot to write instead of speaking; Enter sends, Shift+Enter adds a line, Esc closes.
Right-click the mascot (or press Esc) for Pause, Show History and Quit: paused, the mic and the voice session are off
while coding jobs keep working; click the mascot to wake it. Quit asks first if a job is still running. You can also
just ask: *"pause"*, *"quit"* or *"show me the history"* (the agent finishes speaking first). Show History opens
everything said this session, in the bubble style, for when a reply went by too fast.

Interrupt a spoken reply and the bubble draws a pen stroke through the words you didn't hear.
Show History keeps those words crossed out; Copy includes only the heard part. This uses the
speech-to-speech endpoint's playback truncation and corrected conversation history.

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

## Layout

| Path | What |
|---|---|
| `src/voice_agent/app.py` | entry point: wires the voice session, tools, jobs and face together |
| `src/voice_agent/realtime.py` | client for the OpenAI-Realtime-compatible HF-voice endpoint |
| `src/voice_agent/audio.py` | microphone and speaker (PCM16, sounddevice) with speech-to-speech's echo canceller (`vendor/`) |
| `src/voice_agent/tools.py` | tool registry the voice model calls, and the user's own tools (read, record, run) |
| `src/voice_agent/face_server.py`, `face/` | local page with the mascot and bubble, fed over a websocket |
| `src/voice_agent/jobs/` | session manager and coding-agent adapters (separate PR) |

## Contracts

**Tools** (all return at once): `start_agent(agent, task, cwd?)`, `get_status(job_id?)`,
`steer_agent(text, job_id?)`, `queue_followup(text, job_id?)`, `stop_agent(job_id?)`, `display(text, links?)`, `open_artifact(target)`,
`show_terminal(job_id?)`, `show_history()`, `pause_assistant()`, `quit_assistant()`, `celebrate(message?)`.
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

The browser checks use Playwright and Chromium:

```sh
uv run --with playwright playwright install chromium
uv run --with playwright pytest
```

Set `PLAYWRIGHT_CHROMIUM_EXECUTABLE` to use an existing Chromium binary instead. Browser checks
are skipped when Playwright is not installed; audio and protocol checks do not need audio hardware.
