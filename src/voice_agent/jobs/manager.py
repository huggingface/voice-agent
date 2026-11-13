"""A small persistent job list and an event queue for the desktop controller."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import time
import uuid
from collections import defaultdict, deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from .backends import BACKENDS, SteeringRequiresQueue, SteeringUnsupported, TurnEnded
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
    queued_ids: list[str] = field(default_factory=list)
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
        self._active_inputs: dict[str, str] = {}
        self._redirecting: dict[str, str] = {}
        self._sent: dict[str, asyncio.Future] = {}
        self._delivery_modes: dict[str, str] = {}
        self._session_lock = asyncio.Lock()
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
                    for text, input_id in zip(job.queued, job.queued_ids):
                        self._input(job, text, input_id, "cancelled")
                    job.queued.clear()
                    job.queued_ids.clear()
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

    async def start_agent(self, agent: str, task: str, cwd: str | None = None, *,
                          session_id: str | None = None) -> dict:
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
        input_id = uuid.uuid4().hex
        job = Job(job_id, agent, str(workspace), task, session_id=session_id,
                  queued=[task], queued_ids=[input_id])
        self._jobs[job_id] = job
        self._locks[job_id] = asyncio.Lock()
        self._event(job, "job_started", f"Starting {agent}")
        self._input(job, task, input_id, "starting")
        self._tasks[job_id] = asyncio.create_task(self._work(job), name=f"job-{job_id}")
        return asdict(job)

    async def continue_session(self, agent: str, task: str, session_id: str, cwd: str) -> dict:
        """Queue user-authorized work in an existing native chat, reusing its job."""
        if not session_id or not cwd:
            raise ValueError("An existing session and its working folder are required")
        if not Path(cwd).expanduser().is_dir():
            raise ValueError("This chat's working folder is no longer available")
        async with self._session_lock:
            matches = [job for job in self._jobs.values() if job.agent == agent and job.session_id == session_id]
            if matches:
                job = max(matches, key=lambda j: j.updated_at)
                result = await self.queue_followup(job.job_id, task)
            else:
                job = await self.start_agent(agent, task, cwd, session_id=session_id)
                result = {"job_id": job["job_id"], "accepted": True, "delivery": "queued"}
            return {**result, "session_id": session_id}

    async def get_status(self, job_id: str | None = None) -> dict:
        if job_id is None:
            return {"jobs": [{**asdict(job), "resume_command": self._resume_command(job)}
                             for job in self._jobs.values()]}
        job = self._job(job_id)
        return {**asdict(job), "resume_command": self._resume_command(job),
                "recent_activity": list(self._recent[job_id])}

    @staticmethod
    def _resume_command(job: Job) -> str | None:
        if not job.session_id:
            return None
        if job.agent == "claude":
            args = ["claude", "--resume", job.session_id]
        elif job.agent == "codex":
            args = ["codex", "resume", job.session_id]
        else:
            return None
        return f"cd -- {shlex.quote(job.cwd)} && {shlex.join(args)}"

    async def activity(self, job_id: str, after: int | None = None) -> dict:
        """Read-only public activity; ``after`` is the previous response's byte cursor."""
        job = self._job(job_id)
        if after is not None and (not isinstance(after, int) or after < 0):
            raise ValueError("The activity cursor must be a nonnegative integer")
        data = await asyncio.to_thread(read_trace, self.root, job_id, after)
        return {"job_id": job.job_id, "agent": job.agent, "state": job.state, "cwd": job.cwd,
                "session_id": job.session_id, "resume_command": self._resume_command(job), **data}

    def _input(self, job: Job, text: str, input_id: str, delivery: str) -> None:
        # Submission and later delivery update one row, even across turns.
        append_trace(self.root, job.job_id, "", text, stream="you",
                     entry_id="input:" + input_id, delivery=delivery)

    def _enqueue(self, job: Job, text: str, input_id: str, *, first: bool = False) -> None:
        # Old saved job records can predate receipt IDs.
        while len(job.queued_ids) < len(job.queued):
            job.queued_ids.append(uuid.uuid4().hex)
        pos = 0 if first else len(job.queued)
        job.queued.insert(pos, text)
        job.queued_ids.insert(pos, input_id)
        task = self._tasks.get(job.job_id)
        if task is None or task.done():
            job.state = "starting"
            self._tasks[job.job_id] = asyncio.create_task(self._work(job), name=f"job-{job.job_id}")
        elif job.state in {"completed", "failed", "stopped", "disconnected"}:
            # A failed runner may still be closing its transport. Restart only
            # after its task exits, unless the existing worker consumes the queue.
            def restart(_):
                current = self._tasks.get(job.job_id)
                if job.queued and not self._closed and (current is None or current.done()):
                    job.state = "starting"
                    self._tasks[job.job_id] = asyncio.create_task(self._work(job), name=f"job-{job.job_id}")
            task.add_done_callback(restart)
        self._save()

    def _reject_delivery(self, input_id: str | None, reason: str) -> None:
        future = self._sent.get(input_id)
        if future is not None and not future.done():
            future.set_exception(RuntimeError(reason))
        self._delivery_modes.pop(input_id, None)

    def _discard_queued(self, job: Job, reason: str) -> None:
        for text, input_id in zip(job.queued, job.queued_ids):
            self._input(job, text, input_id, "cancelled")
            self._reject_delivery(input_id, reason)
        job.queued.clear()
        job.queued_ids.clear()

    async def send_followup(self, job_id: str, text: str) -> dict:
        """Compatibility alias for callers that relied on queued delivery."""
        return await self.queue_followup(job_id, text)

    async def queue_followup(self, job_id: str, text: str) -> dict:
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
            input_id = uuid.uuid4().hex
            self._enqueue(job, text, input_id)
            self._input(job, text, input_id, "queued")
            return {"job_id": job_id, "accepted": True, "delivery": "queued",
                    "input_id": input_id, "queued": len(job.queued)}

    async def steer_agent(self, job_id: str, text: str) -> dict:
        """Native steering, or interrupt and continue in the same session."""
        input_id = uuid.uuid4().hex
        try:
            return await self._steer_agent(job_id, text, input_id)
        finally:
            future = self._sent.pop(input_id, None)
            if future is not None and not future.done():
                future.cancel()

    async def _steer_agent(self, job_id: str, text: str, input_id: str) -> dict:
        if self._closed:
            raise RuntimeError("The job manager is closed")
        if not text.strip():
            raise ValueError("An instruction is required")
        job = self._job(job_id)
        sent = asyncio.get_running_loop().create_future()
        async with self._locks.setdefault(job_id, asyncio.Lock()):
            if job.state == "stopping" or job.request:
                raise ValueError("Wait for stopping to finish, or answer the pending question/permission first")
            task = self._tasks.get(job_id)
            running_task = task is not None and not task.done()
            active = running_task and job_id in self._active_inputs
            if running_task and not active and job.state in {"starting", "running"}:
                raise ValueError("The agent is still connecting; retry steering when its turn starts, or queue it")
            self._clear_notifications(job_id)
            self._input(job, text, input_id, "steering" if active else "starting")
            if active:
                runner = self._runners[job_id]
                try:
                    native = getattr(runner, "steer", None)
                    if native is None:
                        raise SteeringUnsupported("This backend needs interrupt and continue")
                    await native(text)
                except SteeringRequiresQueue as exc:
                    self._enqueue(job, text, input_id, first=True)
                    self._input(job, text, input_id, "queued")
                    return {"job_id": job_id, "input_id": input_id, "accepted": True, "delivery": "queued",
                            "queued": len(job.queued), "note": str(exc)}
                except SteeringUnsupported:
                    self._redirecting[job_id] = job.run_id
                    self._sent[input_id] = sent
                    self._delivery_modes[input_id] = "interrupted_and_sent"
                    self._enqueue(job, text, input_id, first=True)
                    self._input(job, text, input_id, "interrupting")
                    try:
                        await asyncio.wait_for(runner.interrupt(), 3)
                    except TurnEnded:
                        self._delivery_modes.pop(input_id, None)  # Finished before interruption.
                    except Exception:
                        if job_id not in self._active_inputs:
                            # The old turn ended before the interrupt reply;
                            # its correction is safe to start without that ack.
                            self._delivery_modes.pop(input_id, None)
                        else:
                            self._redirecting.pop(job_id, None)
                            if input_id in job.queued_ids:
                                pos = job.queued_ids.index(input_id)
                                job.queued_ids.pop(pos)
                                job.queued.pop(pos)
                            self._sent.pop(input_id, None)
                            self._delivery_modes.pop(input_id, None)
                            self._input(job, text, input_id, "failed")
                            self._save()
                            raise
                except TurnEnded:
                    self._sent[input_id] = sent
                    self._enqueue(job, text, input_id, first=True)
                except Exception:
                    self._input(job, text, input_id, "failed")
                    raise
                else:
                    self._input(job, text, input_id, "steered")
                    return {"job_id": job_id, "input_id": input_id, "accepted": True, "delivery": "steered"}
            else:
                self._sent[input_id] = sent
                self._enqueue(job, text, input_id, first=True)
        try:
            delivery = await asyncio.wait_for(asyncio.shield(sent), 5)
        except asyncio.TimeoutError:
            delivery = "interrupting" if input_id in self._delivery_modes else "starting"
        return {"job_id": job_id, "input_id": input_id, "accepted": True, "delivery": delivery}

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
        requests.pop(str(request_id), None)  # The desktop may broadcast resolution before the reply arrives.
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
        input_id = None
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
                    input_id = job.queued_ids.pop(0) if job.queued_ids else uuid.uuid4().hex
                    job.run_id = uuid.uuid4().hex
                    job.state = "running"
                    self._event(job, "job_progress", "Agent is working")
                    self._input(job, prompt, input_id, "starting")

                tracing = False
                assistant_id, assistant_text = None, ""
                async def emit(kind: str, message: str = "", **extra: Any) -> None:
                    nonlocal tracing, assistant_id, assistant_text
                    if kind == "job_input":
                        self._active_inputs[job.job_id] = input_id
                        delivery = self._delivery_modes.pop(input_id, "started")
                        self._input(job, prompt, input_id, delivery)
                        future = self._sent.get(input_id)
                        if future is not None and not future.done():
                            future.set_result(delivery)
                        return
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
                    if kind == "job_requests_resolved":
                        resolved = set(extra.pop("request_ids"))
                        requests = self._requests.get(job.job_id, {})
                        for ident in resolved:
                            requests.pop(ident, None)
                        self._pending = {key: event for key, event in self._pending.items()
                                         if not (event["job_id"] == job.job_id and event["type"] == "job_waiting"
                                                 and str(event.get("request", {}).get("id")) in resolved)}
                        job.request = next(reversed(requests.values()), None) if requests else None
                        if job.state == "waiting_for_user" and not requests:
                            job.state = "running"
                        kind = "job_progress"
                    if kind == "job_waiting":
                        if job.state == "stopping":
                            return  # late prompts cannot turn a stopped turn back into a waiting one
                        job.state = "waiting_for_user"
                        job.request = extra.get("request")
                        if job.request:
                            self._requests.setdefault(job.job_id, {})[str(job.request["id"])] = job.request
                    self._event(job, kind, message, **extra,
                                console_skip=tracing and kind == "job_progress")

                try:
                    result = await runner.run(prompt, job.cwd, job.session_id, emit)
                except Exception:
                    if self._redirecting.get(job.job_id) != job.run_id or job.state == "stopping":
                        raise
                    # Some native streams close on cancellation. Reconnect to
                    # their saved session rather than failing the correction.
                    await runner.close()
                    runner = self._factories[job.agent]()
                    self._runners[job.job_id] = runner
                    result = {"state": "completed", "message": "Continuing with the new instruction"}
                self._active_inputs.pop(job.job_id, None)
                if job.state == "stopping":
                    return
                if self._redirecting.get(job.job_id) == job.run_id:
                    self._redirecting.pop(job.job_id, None)
                    result = {**result, "state": "completed", "message": "Continuing with the new instruction"}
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
                    self._discard_queued(job, "The coding turn failed before this instruction was sent")
                    self._save()
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            job.state = "failed"
            self._reject_delivery(input_id, str(exc))
            self._discard_queued(job, str(exc))
            job.request = None
            self._requests.pop(job.job_id, None)
            self._clear_notifications(job.job_id)
            self._event(job, "job_failed", f"{type(exc).__name__}: {exc}")
            if runner is not None:
                await runner.close()
                self._runners.pop(job.job_id, None)
        finally:
            self._reject_delivery(input_id, "The turn ended before the instruction could be submitted")
            self._active_inputs.pop(job.job_id, None)
            self._redirecting.pop(job.job_id, None)
            if self._tasks.get(job.job_id) is asyncio.current_task():
                self._tasks.pop(job.job_id, None)

    async def stop_agent(self, job_id: str) -> dict:
        job = self._job(job_id)
        async with self._locks.setdefault(job_id, asyncio.Lock()):
            job.state = "stopping"
            self._discard_queued(job, "The job was stopped before this instruction was sent")
            self._reject_delivery(self._active_inputs.get(job_id), "The job was stopped")
            self._clear_notifications(job_id)
            runner = self._runners.get(job_id)
            task = self._tasks.get(job_id)
            detach = bool(runner and getattr(runner, "detach_on_stop", False))
            self._event(job, "job_progress", "Disconnecting desktop monitoring" if detach else "Stopping the coding job")
            if runner and not detach:
                try:
                    await asyncio.wait_for(runner.interrupt(), timeout=3)
                except (Exception, asyncio.CancelledError):
                    pass  # Always finish local cleanup below.
            if task:
                if detach:
                    task.cancel()
                else:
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
            job.state = "disconnected" if detach else "stopped"
            self._event(job, "job_progress", "Stopped monitoring; desktop work may still be running" if detach
                        else "Coding job stopped; edits are retained")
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
