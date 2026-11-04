"""A small persistent job list and an event queue for the desktop controller."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections import defaultdict, deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from .backends import BACKENDS
from .discovery import installed_agents
from .trace import append_trace, plain, read_trace


@dataclass
class Job:
    job_id: str
    agent: str
    cwd: str
    task: str
    state: str = "starting"
    session_id: str | None = None
    message: str = ""
    run_id: str = ""
    updated_at: float = field(default_factory=time.time)
    queued: list[str] = field(default_factory=list)
    request: dict[str, Any] | None = None


class JobManager:
    """Call from one asyncio loop; consume ``events`` in the app controller.

    Follow-ups queue for the next turn, preserving the backend session. A voice
    disconnect must not call ``close``; call it only when the app shuts down.
    """

    def __init__(
        self,
        root: str | Path = "~/.local/share/voice-agent",
        *,
        backends: dict[str, Callable] | None = None,
    ):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.events: asyncio.Queue[dict] = asyncio.Queue()
        self._factories = BACKENDS if backends is None else backends
        self._jobs: dict[str, Job] = {}
        self._runners: dict[str, Any] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._requests: dict[str, dict[str, dict]] = {}
        self._recent = defaultdict(lambda: deque(maxlen=8))
        self._pending: dict[str, dict] = {}
        self._closed = False
        state = self.root / "jobs.json"
        if state.exists():
            data = json.loads(state.read_text())
            for record in data.get("jobs", []):
                job = Job(**record)
                # A saved PID is never authority to control a process after a
                # restart. Resuming requires an explicit follow-up.
                if job.state in {"starting", "running", "stopping", "waiting_for_user"}:
                    job.state = "disconnected"
                    job.message = "App restarted; send a follow-up to resume this session."
                    job.queued.clear()
                    job.request = None
                self._jobs[job.job_id] = job
            self._pending = {event["event_id"]: event for event in data.get("notifications", [])}
            self._save()

    def _save(self) -> None:
        state = {"jobs": [asdict(job) for job in self._jobs.values()],
                 "notifications": list(self._pending.values())}
        target = self.root / "jobs.json"
        temporary = target.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(state, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(target)

    def _event(self, job: Job, kind: str, message: str, **extra: Any) -> dict:
        job.message = message[:8000]
        job.updated_at = time.time()
        event = {"type": kind, "event_id": uuid.uuid4().hex,
                 "job_id": job.job_id, "run_id": job.run_id,
                 "agent": job.agent, "state": job.state,
                 "message": job.message, "timestamp": job.updated_at, **extra}
        self._recent[job.job_id].append({key: event[key] for key in ("type", "message", "timestamp")})
        if kind in {"job_done", "job_failed", "job_waiting"}:
            self._pending[event["event_id"]] = event
        self._save()
        with (self.root / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event, ensure_ascii=False) + "\n")
        self.events.put_nowait(event)
        return event

    def _job(self, job_id: str) -> Job:
        try:
            return self._jobs[job_id]
        except KeyError:
            raise ValueError(f"Unknown job: {job_id}") from None

    def _clear_notifications(self, job_id: str) -> None:
        self._pending = {key: event for key, event in self._pending.items()
                         if event["job_id"] != job_id}

    async def start_agent(self, agent: str, task: str, cwd: str | None = None) -> dict:
        if self._closed:
            raise RuntimeError("The job manager is closed")
        if agent not in self._factories:
            raise ValueError(f"Unknown agent: {agent}; choose {', '.join(self._factories)}")
        if self._factories.get(agent) is BACKENDS.get(agent) and agent not in installed_agents():
            raise ValueError(f"{agent} is not installed or its executable could not be found")
        if not task.strip():
            raise ValueError("A task is required")
        job_id = uuid.uuid4().hex[:12]
        workspace = Path(cwd).expanduser().resolve() if cwd else self.root / "workspaces" / job_id
        workspace.mkdir(parents=True, exist_ok=True)
        job = Job(job_id, agent, str(workspace), task, queued=[task])
        self._jobs[job_id] = job
        self._locks[job_id] = asyncio.Lock()
        self._event(job, "job_started", f"Starting {agent}")
        self._tasks[job_id] = asyncio.create_task(self._work(job), name=f"job-{job_id}")
        return asdict(job)

    async def get_status(self, job_id: str | None = None) -> dict:
        if job_id is None:
            return {"jobs": [asdict(job) for job in self._jobs.values()]}
        return {**asdict(self._job(job_id)), "recent_activity": list(self._recent[job_id])}

    async def activity(self, job_id: str, after: int | None = None) -> dict:
        """Read-only public activity; ``after`` is the previous response's byte cursor."""
        job = self._job(job_id)
        if after is not None and (not isinstance(after, int) or after < 0):
            raise ValueError("The activity cursor must be a nonnegative integer")
        data = await asyncio.to_thread(read_trace, self.root, job_id, after)
        return {"agent": job.agent, "state": job.state, "cwd": job.cwd, **data}

    async def send_followup(self, job_id: str, text: str) -> dict:
        if self._closed:
            raise RuntimeError("The job manager is closed")
        if not text.strip():
            raise ValueError("A follow-up is required")
        job = self._job(job_id)
        async with self._locks.setdefault(job_id, asyncio.Lock()):
            if job.state == "stopping":
                raise ValueError("Wait for the job to stop before sending a follow-up")
            if job.request:
                raise ValueError("Resolve the pending request with respond_to_request first")
            self._clear_notifications(job_id)
            job.queued.append(text)
            task = self._tasks.get(job_id)
            if task is None or task.done():
                job.state = "starting"
                self._tasks[job_id] = asyncio.create_task(self._work(job), name=f"job-{job_id}")
            self._save()
            return {"job_id": job_id, "accepted": True, "delivery": "queued",
                    "queued": len(job.queued)}

    async def respond_to_request(self, job_id: str, request_id: str, response: dict) -> dict:
        """Host-side answer to a native permission/input prompt; never auto-approve."""
        job = self._job(job_id)
        requests = self._requests.get(job_id, {})
        if str(request_id) not in requests:
            raise ValueError("This request is no longer pending")
        await self._runners[job_id].respond(request_id, response)
        # The turn may finish while its reply RPC is being acknowledged. Do
        # not turn a completed job back into a running one with a late reply.
        if self._requests.get(job_id) is not requests:
            return {"job_id": job_id, "accepted": True}
        requests.pop(str(request_id))
        matches = [key for key, event in self._pending.items()
                   if event["job_id"] == job_id and event["type"] == "job_waiting"
                   and str(event.get("request", {}).get("id")) == str(request_id)]
        for key in matches:
            self._pending.pop(key)
        remaining = list(requests.values())
        job.request = remaining[-1] if remaining else None
        job.state = "waiting_for_user" if remaining else "running"
        self._event(job, "job_progress", "Request answered")
        return {"job_id": job_id, "accepted": True}

    async def answer_question(self, job_id: str, answers: list[list[str]]) -> dict:
        """Answer the current ordinary question; never a tool approval request."""
        job = self._job(job_id)
        request = job.request or {}
        method = request.get("method")
        if method not in {"question", "item/tool/requestUserInput"}:
            raise ValueError("The current request is not a question; permissions need a user decision")
        if not isinstance(answers, list) or not answers or any(
            not isinstance(group, list) or not group or any(not isinstance(a, str) for a in group)
            for group in answers
        ):
            raise ValueError("Provide one non-empty list of answer strings per question")
        params = request.get("params") or {}
        questions = params.get("questions") or []
        if len(answers) != (len(questions) or 1):
            raise ValueError("Provide one answer group for each pending question")
        response = {"answers": answers}
        if method == "item/tool/requestUserInput":
            if not questions or any(not q.get("id") for q in questions):
                raise ValueError("Codex did not provide question ids")
            response = {"answers": {q["id"]: {"answers": a} for q, a in zip(questions, answers)}}
        return await self.respond_to_request(job_id, str(request["id"]), response)

    async def _work(self, job: Job) -> None:
        runner = self._runners.get(job.job_id)
        try:
            if runner is None:
                runner = self._factories[job.agent]()
                self._runners[job.job_id] = runner
            while True:
                async with self._locks[job.job_id]:
                    if not job.queued or job.state == "stopping":
                        self._tasks.pop(job.job_id, None)
                        return
                    prompt = job.queued.pop(0)
                    job.run_id = uuid.uuid4().hex
                    job.state = "running"
                    self._event(job, "job_progress", "Agent is working")
                    append_trace(self.root, job.job_id, job.run_id, prompt, stream="you", entry_id="prompt")

                tracing = False
                assistant_id, assistant_text = None, ""
                async def emit(kind: str, message: str = "", **extra: Any) -> None:
                    nonlocal tracing, assistant_id, assistant_text
                    if kind == "job_trace":
                        tracing = True
                        if extra.get("stream") == "assistant":
                            ident = extra.get("entry_id")
                            previous = assistant_text if ident == assistant_id and extra.get("append") else ""
                            assistant_id, assistant_text = ident, (previous + plain(message))[:8000]
                        append_trace(self.root, job.job_id, job.run_id, message, **extra)
                        return  # console output never expands voice status or steals notifications
                    if "session_id" in extra:
                        job.session_id = extra.pop("session_id")
                    if kind == "job_waiting":
                        job.state = "waiting_for_user"
                        job.request = extra.get("request")
                        if job.request:
                            self._requests.setdefault(job.job_id, {})[str(job.request["id"])] = job.request
                    self._event(job, kind, message, **extra,
                                console_skip=tracing and kind == "job_progress")

                result = await runner.run(prompt, job.cwd, job.session_id, emit)
                if job.state == "stopping":
                    return
                job.session_id = result.get("session_id", job.session_id)
                job.request = None
                self._requests.pop(job.job_id, None)
                self._clear_notifications(job.job_id)
                job.state = result.get("state", "completed")
                kind = "job_failed" if job.state == "failed" else "job_done"
                # A queued continuation means this job is still working. Keep
                # intermediate turns in the trace, without announcing "done".
                if job.queued and job.state == "completed":
                    kind = "job_progress"
                message = result.get("message", "Agent turn finished")
                console = {}
                if assistant_text.strip() and assistant_text.strip() == plain(message)[:8000].strip():
                    # Keep the spoken/result summary, but do not repeat an
                    # already captured final reply as a console status paragraph.
                    console["console_message"] = "Turn failed" if job.state == "failed" else "Turn completed"
                self._event(job, kind, message, **console)
                if job.state == "failed":
                    job.queued.clear()
                    self._save()
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            job.state = "failed"
            job.queued.clear()
            job.request = None
            self._requests.pop(job.job_id, None)
            self._clear_notifications(job.job_id)
            self._event(job, "job_failed", f"{type(exc).__name__}: {exc}")
            if runner is not None:
                await runner.close()
                self._runners.pop(job.job_id, None)
        finally:
            if self._tasks.get(job.job_id) is asyncio.current_task():
                self._tasks.pop(job.job_id, None)

    async def stop_agent(self, job_id: str) -> dict:
        job = self._job(job_id)
        async with self._locks.setdefault(job_id, asyncio.Lock()):
            job.state = "stopping"
            job.queued.clear()
            self._clear_notifications(job_id)
            self._event(job, "job_progress", "Stopping the coding job")
            runner = self._runners.get(job_id)
            task = self._tasks.get(job_id)
            if runner:
                try:
                    await asyncio.wait_for(runner.interrupt(), timeout=3)
                except (Exception, asyncio.CancelledError):
                    pass  # Always finish local cleanup below.
            if task:
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=3)
                except (Exception, asyncio.CancelledError):
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if runner:
                await runner.close()
                self._runners.pop(job_id, None)
            job.request = None
            self._requests.pop(job_id, None)
            job.state = "stopped"
            self._event(job, "job_progress", "Coding job stopped; edits are retained")
            return asdict(job)

    def pending_notifications(self) -> list[dict]:
        """Replay after reconnect; acknowledge only after the app delivers one."""
        return [dict(event) for event in self._pending.values()]

    def acknowledge(self, event_id: str) -> None:
        self._pending.pop(event_id, None)
        self._save()

    async def close(self) -> None:
        self._closed = True
        for job_id in list(self._runners.keys() | self._tasks.keys()):
            if job_id in self._tasks:
                await self.stop_agent(job_id)
            else:
                await self._runners.pop(job_id).close()
