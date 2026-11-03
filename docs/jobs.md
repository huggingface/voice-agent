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
# await manager.stop_agent(job["job_id"])

# At application shutdown, not on a temporary voice disconnection:
await manager.close()
```

`start_agent` schedules work and returns a job ID without waiting for a backend
connection or an agent turn. Each new job gets its own working directory unless
`cwd` is supplied. Names are `claude`, `codex` and `opencode`. The host must already
have the relevant CLI and login configured.

The adapters use Claude Agent SDK, Codex app-server over stdio, and a loopback
OpenCode HTTP/SSE server. Runtime Python dependencies are `claude-agent-sdk` and
`httpx` (imported only for the backend that needs them). The manager itself and
its fake-backend checks use the standard library. Python 3.11 or later is needed.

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

Responses use the native backend's schema:

- Claude tool permissions: `{"decision": "allow"}` or `{"decision": "deny"}`.
- Codex: the result object for the request's `method`; for command/file approval,
  `{"decision": "accept"}` or `{"decision": "decline"}`. User-input requests use
  the `answers` structure from Codex's app-server schema.
- OpenCode permissions: `{"reply": "once"}` or `{"reply": "reject"}` (the native
  `always` choice is also supported). Questions: `{"answers": [["answer"]]}`.

This is a host integration hook; permission answers are not automatically
derived from arbitrary voice-model output. Ordinary follow-ups cannot resolve
a pending permission request. Existing CLI permission policies are retained.

For Claude, a `PreToolUse` hook auto-approves `Write` and `Edit` only when the
absolute file target resolves inside that job's workspace. The resolved path
is passed back to the tool. Outside paths, symlink escapes and ambiguous relative
paths fall through to the normal permission flow, as does Bash. Native deny and
explicit ask rules still apply. The session remains in `default` permission mode;
it does not enable the broader `acceptEdits` mode's shell filesystem approvals.

## Persistence and checks

The root contains an atomically replaced `jobs.json`, an append-only
`events.jsonl`, and `workspaces/<job_id>/`. Use one manager per root. On app
restart, formerly active jobs become `disconnected`; nothing is relaunched or
sent to a model automatically. An explicit follow-up resumes the saved session.
This does not reconnect to old processes or control a PID read from disk.
Recent-action history starts fresh after restart; the journal retains it.

Four small offline checks cover workspace edit boundaries, background work and
queued follow-ups, notification replay/acknowledgment, stop, request handoff and failure:

```bash
PYTHONPATH=src python -m unittest discover -s tests -p test_jobs.py -v
```

Read-only native checks also established a Claude SDK control connection, a
Codex initialization/empty-thread handshake, and an OpenCode server/session/
OpenAPI connection. No model prompts were sent. Inference, real editing,
microphone playback, hosted HF auth and app integration remain live checks.
