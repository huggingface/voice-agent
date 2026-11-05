# Coding jobs

`voice_agent.jobs` runs local coding agents alongside the voice session. The
desktop controller owns one `JobManager` on its asyncio loop. Root package setup,
the voice client and the desktop UI are separate changes.

```python
from voice_agent.jobs import JobManager

manager = JobManager()  # ~/.local/share/voice-agent
job = await manager.start_agent("claude", "Build a personal website")
status = await manager.get_status(job["job_id"])
await manager.send_followup(job["job_id"], "Use a blue background")
# For an ordinary question, using one answer group per question:
# await manager.answer_question(job["job_id"], [["8080"]])
# await manager.stop_agent(job["job_id"])

# At application shutdown, not on a temporary voice disconnection:
await manager.close()
```

`start_agent` schedules work and returns a job ID without waiting for a backend
connection or an agent turn. Each new job gets its own working directory unless
`cwd` is supplied. Names are `claude`, `codex`, `opencode` and `hermes`. The host must already
have the relevant CLI and login configured.

The adapters use Claude Agent SDK, Codex app-server over stdio, a loopback
OpenCode HTTP/SSE server, and Hermes ACP (`hermes acp`) over stdio. Runtime Python dependencies are `claude-agent-sdk` and
`httpx` (imported only for the backend that needs them). The manager itself and
its fake-backend checks use the standard library. Python 3.11 or later is needed.

`installed_agents()` returns registered agents whose executables are found, including
Claude’s bundled SDK CLI and its standard install locations. It never launches a
process or checks login. Native starts reject a missing executable before creating
a job, workspace or start event. The app can pass this list into the voice session
at startup; installing a CLI or configuring credentials are separate steps.

Follow-ups are **queued for the next turn** in the same backend session. The
tool response says `delivery: queued`; it does not claim live steering. A stop
discards queued follow-ups, requests a native interrupt, and closes the owned
backend. A stop retains file edits. Interrupting voice playback does not call
`stop_agent`.

## Controller events

Read `await manager.events.get()` continuously. Every event is a JSON-ready dict
with `type`, `event_id`, `job_id`, `run_id`, `agent`, `state`, `message`, and
`timestamp`. Types are `job_started`, `job_progress`, `job_waiting`, `job_done`,
and `job_failed`. Additional fields can include a native `request`.

Waiting, completion and failure notifications persist in `jobs.json` until
`manager.acknowledge(event_id)`. After voice reconnect, use
`manager.pending_notifications()` to recover undelivered notifications. The
controller must deduplicate live events and replay by `event_id`, defer speech
until the user's turn ends, and acknowledge after delivery. If a notification
is no longer pending (for example because the user stopped or continued the
job), do not announce the stale event. `job_progress` updates the UI/status; it
does not need a spoken response for every action.

`job_done` means the coding agent reported a completed turn, with its result in
`message`. It does not verify the produced site, video or tests. Queued turns
emit progress rather than an intermediate done notification. `get_status`
returns the last message and up to eight recent visible actions. Private
reasoning is not included.

## Native requests

For a `job_waiting` event, show the attached `request` and collect the user's
answer. Acknowledging the spoken question does not grant permission. The host
can answer using:

```python
await manager.respond_to_request(job_id, request_id, response)
```

Ordinary questions can instead use the guarded common method:

```python
await manager.answer_question(job_id, [["8080"]])
```

Each inner list contains the answer(s) to one question. This accepts only a
pending `question` or Codex `item/tool/requestUserInput` request. It rejects
permission/approval requests before calling a backend. OpenCode and Hermes use
the common answer groups; Codex receives answers keyed by its native question
IDs. The voice host can expose this question-only path while keeping permission
answers behind the user's buttons. OpenCode question events carry their actual
question text so the voice model can relay it.

A turn can finish before the reply RPC is acknowledged. In that case a late
acknowledgment retains its completed state and completion notification.

Responses use the native backend's schema:

- Claude tool permissions: `{"decision": "allow"}` or `{"decision": "deny"}`.
- Codex: the result object for the request's `method`; for command/file approval,
  `{"decision": "accept"}` or `{"decision": "decline"}`. User-input requests use
  the `answers` structure from Codex's app-server schema.
- OpenCode permissions: `{"reply": "once"}` or `{"reply": "reject"}` (the native
  `always` choice is also supported). Questions: `{"answers": [["answer"]]}`.
- Hermes permissions: `{"decision": "allow"}` or `{"decision": "deny"}` (mapped
  to the offered ACP `outcome`), or a native ACP `{"outcome": ...}` object.
  Questions (`elicitation/create` or `clarify`): `{"answer": "..."}` or
  `{"answers": [["answer"]]}` (or a native `{"action": "accept", ...}`).

Coding sessions use automatic approvals by default, including after resuming:

- **Claude:** `permission_mode="auto"` delegates approval to Claude's native
  automatic reviewer. The former workspace-only Write/Edit hook is removed.
  Native rules and the `can_use_tool` callback still handle requests that need
  a person. See [SDK permissions](https://code.claude.com/docs/en/agent-sdk/permissions).
- **Codex:** `thread/start` and `thread/resume` set `approvalPolicy="on-request"`,
  `approvalsReviewer="auto_review"` and `sandbox="workspace-write"`. The reviewer
  can approve or deny requests at the sandbox boundary; organization requirements
  still apply. See [automatic review configuration](https://learn.chatgpt.com/docs/config-file/config-advanced#approval-policies-and-sandbox-modes).
- **OpenCode:** like `opencode run --auto`, the adapter replies `once` to
  permission requests. The server enforces explicit deny rules before emitting
  requests, so those rules stay intact. Questions still go to the user. See
  [auto mode](https://opencode.ai/docs/permissions/#auto-mode).
- **Hermes:** after `session/new` or `session/resume`, the adapter sets
  `session/set_mode` to `dont_ask` (auto-approving session file edits except
  sensitive paths such as `.env`, `.git` and `.ssh`). Dangerous commands and
  sensitive edits still emit `session/request_permission`, and user questions
  still reach the host via `elicitation/create` or `clarify`.

Use current coding CLIs that support these modes. Unsupported configurations
fail through the normal job error path. Requests that still reach `job_waiting`
require a host response; ordinary follow-ups and voice-model output cannot
answer them.

## Persistence and checks

The root contains an atomically replaced `jobs.json`, an append-only
`events.jsonl`, and `workspaces/<job_id>/`. Use one manager per root. On app
restart, formerly active jobs become `disconnected`; nothing is relaunched or
sent to a model automatically. An explicit follow-up resumes the saved session.
This does not reconnect to old processes or control a PID read from disk.
Recent-action history starts fresh after restart; the journal retains it.

Five small offline checks cover CLI discovery, missing-executable rejection,
automatic approvals and question handoff, background work and
queued follow-ups, notification replay/acknowledgment, stop, request handoff and failure:

```bash
PYTHONPATH=src python -m unittest discover -s tests -p test_jobs.py -v
```

Read-only native checks also established a Claude SDK control connection, a
Codex initialization/empty-thread handshake, and an OpenCode server/session/
OpenAPI connection. No model prompts were sent. Inference, real editing,
microphone playback, hosted HF auth and app integration remain live checks.

The OpenCode 1.19.5 control check also created a session and observed native
HTTP/SSE `message.part.updated` events from a `noReply=true` user message. The
upstream prompt path returns before the model loop for that flag; no inference
was requested. Ordinary question replies and completion races are covered offline.

### Read-only activity experiment

`await manager.activity(job_id, after=None)` reads saved public activity without consuming
`manager.events` or acknowledging voice notifications. It returns `agent`, `state`, `cwd`,
`lines`, `next`, `more` and `reset`. Pass `next` back as `after`; these are opaque byte cursors,
not line counts. An initial read starts in the journal's recent 256 KiB; subsequent reads
advance over complete records, including other jobs' records, while returning only this job.
A partial final write is retried on the next read. Job IDs are validated before reading.

Each line has `seq`, `kind` (`you`, `message`, `tool`, `output`, `ask`, `status`), `text`,
`tool`, `id` and `append`. `id` identifies a display row within a turn: append text when
`append` is true, otherwise replace that row's text. This reconciles native deltas with final
snapshots without duplicating output. Clear displayed rows on `reset`. `more` means another
bounded read is available. Ordinary questions and approvals appear as `ask` text; the viewer
has no reply or permission controls.

New turns retain delivered prompts, public agent text, tool arguments, and public tool results
in `events.jsonl` as `job_trace` records. These records never enter the voice queue or status
summary. Native short summaries remain available to voice, but are omitted from the activity
projection after rich output starts. Older jobs still show their saved progress and results.
Reasoning/thinking blocks, binary image/audio blocks and internal control frames are excluded.
Terminal escape controls are stripped; the viewer must still render all text as literal text.
Each trace record is capped at 16,000 characters with a truncation marker. Capture follows what
the native interface exposes: upstream output may already be shortened. Closing a viewer or
stopping reads does not stop the job. This API has no HTTP listener; the local UI host owns access.

### Steer now or queue for later

The host has two separate calls:

- `await manager.queue_followup(job_id, text)` preserves the active turn and queues the instruction
  for the next one. `send_followup` remains an internal compatibility alias for this behavior.
- `await manager.steer_agent(job_id, text)` changes direction now. Codex uses `turn/steer`, with
  `expectedTurnId` to protect against steering the wrong turn. Claude, OpenCode and Hermes interrupt
  the active turn and submit the correction as the next turn in the same session. Previously queued
  instructions remain behind that correction. If the turn finishes during steering, the correction
  starts normally instead. An idle job starts a turn; a still-connecting job asks the caller to retry
  or queue. Pending questions/permissions must be resolved first; steering never approves them.

Both calls return `job_id`, `input_id`, `accepted` and `delivery`. Native steering returns `steered`;
queued delivery returns `queued`; an interrupt followed by a successful prompt write returns
`interrupted_and_sent`; a normal new prompt write returns `started`. If the native turn takes time
stopping or connecting, steering waits up to 5 seconds for submission, then returns `interrupting`
or `starting`. This is an accepted operation: do not resubmit it automatically. The receipt updates
when its prompt is sent. Delivery means the interface accepted/submitted the input, not that the
model has already acted on it.

Activity `you` rows now carry `delivery` and keep one stable `id` across submission and delivery.
Render updates in place: `queued` → `starting` → `started`, or `steering` → `steered`, or
`interrupting` → `interrupted_and_sent`. `failed`/`cancelled` explain instructions that were not sent.
Stopping a job still discards its queued work. Voice disconnection and closing a console do not.

Claude partial output is enabled with `include_partial_messages=True`. Public text and tool-input
JSON deltas update the same rows as their final SDK snapshots; thinking/signature deltas remain
excluded. This streams generated text and tool arguments; tool results still appear when the native
SDK supplies them, so it does not make an otherwise buffered shell tool stream its stdout.

Protocol references: [Codex steering](https://learn.chatgpt.com/docs/app-server#steer-an-active-turn),
[Claude streaming output](https://code.claude.com/docs/en/agent-sdk/streaming-output),
[Claude streaming input](https://code.claude.com/docs/en/agent-sdk/streaming-vs-single-mode).

### Native session IDs

`get_status(job_id)` (and each job in `get_status().jobs`) exposes the native `session_id`,
which is different from voice-agent's short `job_id`. The activity response now also includes
`job_id`, `session_id` and `resume_command`, so the console can show/copy them even after a restart.
The ID and command are `null` until the backend reports its native session.

For Claude and Codex, `resume_command` changes to the job's working folder and runs
`claude --resume <session_id>` or `codex resume <session_id>`. All shell arguments are quoted.
The app only returns the command; it never executes it. Other backends still expose their native
ID, but have no generated resume command here. These commands resume a stored conversation;
they do not attach a native terminal to the app's already running headless process. Let its current
turn finish before continuing the same conversation in a second client.
