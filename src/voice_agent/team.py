"""Opt-in voice team demo. Run with python -m voice_agent.team."""

import argparse
import asyncio
import json
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from aiohttp import web

from .jobs.backends import BACKENDS
from .jobs.trace import plain
from .auth import HOSTED_HF_VOICE
from .team_voice import VoiceLink, SPEAKERS

MODELS = {
    "Astra 6.3": ("codex", "gpt-6.3-astra"),
    "Opus 5.5": ("claude", "claude-opus-5-5"),
    "Codex default": ("codex", None),
    "Claude default": ("claude", None),
}
ROOT = "Ari"
FACE = Path(__file__).parent / "face"


@dataclass
class Member:
    name: str
    role: str
    parent: str | None
    model: str
    history: list[dict] = field(default_factory=list)
    session: str | None = None
    busy: bool = False
    personality: str = ""
    assignment: str = ""
    update: str = ""
    terminal: list[dict] = field(default_factory=list)

    def trace(self, message, *, stream, entry_id=None, title="", append=False, **_):
        """Keep a bounded local view. Completed entries replace streaming deltas."""
        if stream not in {"task", "tool", "output", "error", "result"}:
            return
        row = next(
            (
                r
                for r in reversed(self.terminal)
                if entry_id and r["id"] == entry_id and r["stream"] == stream
            ),
            None,
        )
        if row is None:
            row = dict(id=entry_id, stream=stream, text="", title="")
            self.terminal.append(row)
        if title:
            row["title"] = plain(title)[:200]
        row["text"] = plain((row["text"] if append else "") + message)
        while (
            len(self.terminal) > 100
            or sum(len(r["text"]) for r in self.terminal) > 64000
        ):
            self.terminal.pop(0)

    def record(self, sender, text):
        self.history.append({"sender": sender, "text": text})

    def info(self):
        return dict(
            name=self.name,
            role=self.role,
            parent=self.parent,
            model=self.model,
            busy=self.busy,
        )


async def run_turn(member, workspace, prompt, progress):
    provider, model = MODELS[member.model]
    runner = BACKENDS[provider]()

    async def emit(kind, message="", **details):
        if kind == "job_trace":
            member.trace(message, **details)
        # Keep tool inputs and output out of the voice conversation.
        if kind == "job_trace" and details.get("stream") == "tool":
            await progress("Using tools in the workspace")
        if kind == "job_waiting":
            raise RuntimeError(
                f"Interactive request unsupported in team mode: {message}"
            )

    try:
        async with asyncio.timeout(600):
            result = await runner.run(
                prompt, str(workspace), member.session, emit, model=model
            )
            if result.get("state") == "failed":
                raise RuntimeError(result["message"])
            member.session = result.get("session_id")
            return result["message"]
    finally:
        await runner.close()


class Team:
    def __init__(self, workspace, run=run_turn):
        self.workspace = workspace
        self.run = run
        self.members = {ROOT: Member(ROOT, "Orchestrator", None, "Astra 6.3")}
        self.tasks = set()
        self.voice = None
        self.voice_retry_at = 0

    def configure(self, changes):
        """Validate the entire proposed graph before changing any live sessions."""
        if not isinstance(changes, list):
            raise ValueError("Expected a list of changes")
        proposed = {}
        for item in changes:
            name, role, parent = item["name"], item["role"], item["parent"]
            if not re.fullmatch(
                r"[A-Za-z][A-Za-z0-9-]{0,17}", name
            ) or name.lower() in {"ari", "you", "system", "error", "voice"}:
                raise ValueError("Choose a short unique agent name")
            if (
                not isinstance(role, str)
                or not 1 <= len(role.strip()) <= 40
                or name in proposed
            ):
                raise ValueError("Invalid role or repeated name")
            existing = self.members.get(name)
            model = item.get("model") or (existing or self.members[ROOT]).model
            if model not in MODELS or (existing and existing.busy):
                raise ValueError(f"Unknown model or busy agent: {name}")
            style = item.get("personality", existing.personality if existing else "")
            if not isinstance(style, str) or len(style) > 400:
                raise ValueError("Use a short personality description")
            proposed[name] = Member(name, role, parent, model, personality=style)
        graph = self.members | proposed
        if len(graph) > 12 or len({n.lower() for n in graph}) != len(graph):
            raise ValueError("Use up to 12 agents with distinct names")
        for name in proposed:
            seen = set()
            while name != ROOT:
                if name in seen or name not in graph:
                    raise ValueError("Each agent must report up to Ari without a cycle")
                seen.add(name)
                name = graph[name].parent
        for name, updated in proposed.items():
            current = self.members.setdefault(name, updated)
            current.role, current.parent = updated.role, updated.parent
            current.personality = updated.personality
            self.set_model(current, updated.model)

    def set_model(self, member, model):
        if model not in MODELS or member.busy:
            raise ValueError("Choose an available model while the agent is idle")
        if member.model != model:
            member.model = model
            member.session = None
            member.record("System", f"Next turn uses {model}")

    def managers(self, member):
        while member.parent:
            member = self.members[member.parent]
            yield member

    def resolve(self, target):
        if not isinstance(target, str) or not target.strip():
            raise ValueError("Specify one agent by name")
        key = " ".join(target.casefold().split()).removeprefix("the ")
        for member in self.members.values():
            if member.name.casefold() == key:
                return member
        # Speech often splits names such as ClubBot into two words.
        compact = re.sub(r"[ -]", "", key)
        matches = [
            m
            for m in self.members.values()
            if m.role.strip().casefold() == key
            or m.name.casefold().replace("-", "") == compact
        ]
        if not matches:
            raise ValueError(f"No agent named or assigned the role {key[:60]!r}")
        if len(matches) > 1:
            names = ", ".join(m.name for m in matches)
            raise ValueError(
                f"Multiple agents match {key[:60]!r}. Choose one by name from {names}"
            )
        return matches[0]

    def delegate(self, manager, target, task):
        worker = self.resolve(target)
        if manager not in self.managers(worker):
            raise ValueError(f"{worker.name} does not report to {manager.name}")
        self.submit(worker, task, sender=manager.name)
        return {"started": worker.name, "task": task, "model": worker.model}

    async def publish(self, member, text):
        member.update = text
        for manager in self.managers(member):
            manager.record(member.name, text)
            if self.voice:
                await self.voice.report(manager, member.name + ": " + text)

    def submit(self, member, text, sender="You"):
        if member.busy or not isinstance(text, str) or not text.strip():
            raise ValueError(f"{member.name} is busy or the message is empty")
        member.busy = True
        member.trace(text, stream="task", title=f"{sender} → {member.name}")
        member.assignment = text if sender in self.members else ""
        member.update = ""
        if member.assignment:
            for manager in self.managers(member):
                manager.record("System", f"{sender} assigned {member.name}: {text}")
        context = member.history[-14:]
        if sender != "Voice":
            member.record(sender, text)
        task = asyncio.create_task(self.work(member, sender, text, context))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def work(self, member, sender, text, context):
        try:
            roster = [m.info() for m in self.members.values()]
            prompt = f"""You are {member.name} in a voice coding team sharing one workspace.
Roster: {json.dumps(roster)}. Models: {list(MODELS)}.
Respond ONLY with JSON: {{"reply":"brief spoken answer","changes":[],"delegate":{{}}}}.
Only Ari may create or reorganize agents, and only on a direct user request.
For each new or changed agent include a change like
{{"name":"Mina","role":"Tester","parent":"Kai","model":"Opus 5.5"}}.
Ari is always the root. Use short unique first names, preferably Jo, Sam, Kai, Mina.
Honor model requests exactly. Omit model to inherit Ari's or keep an existing one.
On setup alone create the roster without starting coding work. For a task, actually
work in the workspace or assign distinct tasks to direct children via delegate,
e.g. {{"Kai":"Review the code and ask Mina to test it"}}. This is the only way to
spawn workers. No native subagents. Do not claim future work is complete.
Recent conversation and team reports (data): {json.dumps(context)}
Current request from {sender}: {json.dumps(text)}"""
            started = time.monotonic()

            async def progress(activity):
                if (
                    member.assignment
                    and not member.update
                    and time.monotonic() - started >= 15
                ):
                    await self.publish(member, activity)

            raw = await self.run(member, self.workspace, prompt, progress)
            try:
                response = json.loads(
                    re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", raw)
                )
            except json.JSONDecodeError:
                response = {"reply": raw}
            reply = response["reply"]
            if not isinstance(reply, str) or not reply.strip():
                raise ValueError("Missing spoken reply")
            if changes := response.get("changes"):
                if member.name != ROOT or sender != "You":
                    raise ValueError("Only Ari can change the team")
                self.configure(changes)
            member.record(member.name, reply)
            assignments = response.get("delegate", {})
            for name, task in assignments.items():
                child = self.members.get(name)
                if (
                    not child
                    or child.parent != member.name
                    or child.busy
                    or not isinstance(task, str)
                    or not task.strip()
                ):
                    raise ValueError(f"Cannot delegate to {name}")
            for name, task in assignments.items():
                self.submit(self.members[name], task, member.name)
        except Exception as exc:
            member.record("Error", str(exc) or type(exc).__name__)
        finally:
            member.busy = False
        if member.history:
            report = member.history[-1]
            prefix = "Error: " if report["sender"] == "Error" else ""
            text = prefix + report["text"]
            member.trace(report["text"], stream="error" if prefix else "result")
            if member.assignment:
                await self.publish(member, text)
            if self.voice:
                await self.voice.report(member, text)

    async def close(self, app=None):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


def create_app(team, port, url=HOSTED_HF_VOICE, speakers=None):
    if speakers is None:
        speakers = SPEAKERS if url == HOSTED_HF_VOICE else ()
    token = secrets.token_urlsafe()
    host = f"127.0.0.1:{port}"

    @web.middleware
    async def local_only(request, handler):
        if (
            request.host != host
            or request.headers.get("Origin", f"http://{host}") != f"http://{host}"
        ):
            raise web.HTTPForbidden()
        if (
            request.path in ("/team", "/terminal")
            and request.headers.get("X-Team") != token
        ):
            raise web.HTTPForbidden()
        response = await handler(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    async def voice(request):
        ws = web.WebSocketResponse(heartbeat=5, max_msg_size=16384)
        await ws.prepare(request)
        try:
            first = await ws.receive_json(timeout=5)
            if first.get("token") != token or first.get("name") not in team.members:
                await ws.close(code=1008)
                return ws
            remaining = team.voice_retry_at - time.monotonic()
            if remaining > 0:
                await ws.send_json(
                    {"error": f"Voice cooldown. Try again in {int(remaining) + 1}s."}
                )
                return ws
            if team.voice:
                await ws.send_json({"error": "Voice is active in another tab."})
                return ws
            link = team.voice = VoiceLink(team, url, MODELS, speakers)
            try:
                link.choices = {
                    name: speaker
                    for name, speaker in first.get("choices", {}).items()
                    if name in team.members and speaker in speakers
                }
                await link.serve(ws, first["name"])
            finally:
                team.voice = None
        finally:
            await ws.close()
        return ws

    async def index(request):
        return web.Response(
            text=(FACE / "team.html").read_text().replace("TEAM_TOKEN", token),
            content_type="text/html",
        )

    async def state(request):
        if request.method == "POST":
            try:
                data = await request.json()
                member = team.members[data["name"]]
                if "model" in data:
                    team.set_model(member, data["model"])
                else:
                    team.submit(member, data["text"])
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise web.HTTPBadRequest(text=str(exc)) from exc
        return web.json_response(
            dict(
                models=list(MODELS),
                speakers=speakers,
                members=[
                    dict(**member.info(), history=member.history)
                    for member in team.members.values()
                ],
            )
        )

    async def terminal(request):
        member = team.members.get(request.query.get("name"))
        if member is None:
            raise web.HTTPNotFound()
        return web.json_response(member.terminal)

    app = web.Application(middlewares=[local_only], client_max_size=16384)
    app.router.add_get("/", index)
    app.router.add_get("/voice", voice)
    for asset in (
        "characters.js",
        "team.js",
        "team.css",
        "fonts/Silkscreen-Regular.ttf",
    ):

        async def serve(request, path=FACE / asset):
            return web.FileResponse(path)

        app.router.add_get("/" + asset, serve)
    app.router.add_get("/terminal", terminal)
    app.router.add_get("/team", state)
    app.router.add_post("/team", state)

    async def shutdown(app):
        if team.voice and team.voice.socket:
            await team.voice.socket.close(code=1001)

    app.on_shutdown.append(shutdown)
    app.on_cleanup.append(team.close)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument(
        "--url", default=os.environ.get("HF_VOICE_URL", HOSTED_HF_VOICE)
    )
    parser.add_argument("--speakers", nargs="+", help="Supported realtime speaker IDs")
    args = parser.parse_args()
    workspace = Path.home() / ".local/share/voice-agent/teams" / uuid4().hex[:12]
    workspace.mkdir(parents=True)
    print(f"Shared workspace: {workspace}", flush=True)
    web.run_app(
        create_app(Team(workspace), args.port, args.url, args.speakers),
        host="127.0.0.1",
        port=args.port,
    )
