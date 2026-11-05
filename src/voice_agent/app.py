"""Entry point: voice session + face window + tools, wired together.

    voice-agent --url https://<hf-voice load balancer>      (token from $HF_TOKEN)
"""

import argparse
import asyncio
import contextlib
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path

from .face_server import FaceServer
from .realtime import RealtimeSession
from . import tools as user_tools  # the user's own tools: tools/<name>/tool.json + run (see make_tool)
from .tools import Tools

from .attachments import file_inputs, take_screenshot

log = logging.getLogger("voice_agent")

INSTRUCTIONS = """You are a friendly voice assistant on the user's desktop. You don't write code yourself:
you start coding agents (Claude Code, Codex, OpenCode) with start_agent and look after them while they work.
When the user asks for something to be built or changed, call start_agent at once with their request as the task;
don't ask for details first, the coding agent can ask. Use Claude Code unless the user names another agent.
Keep spoken answers short: one or two sentences. Tools return at once; jobs keep running in the background.
When asked how a job is going, call get_status and summarise it in plain words.
Messages marked [background event] come from the system, not the user: tell the user briefly what happened.
When a job is done, say where the result is and use display to show a link, or open_artifact to open it.
When a job needs permission, say what it wants to do and ask the user to click Allow or Deny in the bubble;
you cannot answer permission requests yourself. When a job asks a question, read it to the user and pass
their answer on with answer_question.
When the user shares files or a screenshot, pass their full paths to the coding agent in the task or a follow-up.
While a job is working, use steer_agent when the user changes direction or wants something done now, and
queue_followup for things to do after the current turn. Tell the user which one happened ("delivery" in the result).
Ask before stopping a job.
When the user wants a new ability you don't have (e.g. "a tool that opens folders in Finder"), call make_tool:
a coding agent builds it in about a minute and the user clicks ADD. To change one of their tools, call make_tool
with its name. After ADD you can call the tool directly."""

# The brief for a job that builds or changes one of the user's tools. {what} is the user's request.
TOOL_BRIEF = """{intro}: {what}

Work only in this folder. It must contain:
- tool.json: {{"name": "{name}", "description": "<one short line saying what it does>",
  "parameters": <a JSON Schema object for its arguments>, "run": ["./run"]}}
- run: an executable script (any language already on this machine) that reads one JSON object of arguments
  on stdin, does the work, and prints one JSON object on stdout: a short result, or {{"error": "..."}}.
It must finish well within 20 seconds. Don't install anything system-wide; ask first if you would need to.
Try it once with sample arguments, then say in one sentence what the tool does."""

try:  # the agents the jobs backend supports; Hermes appears here once it is registered
    from .jobs.backends import BACKENDS
    AGENTS = list(BACKENDS)
except ImportError:
    AGENTS = []
ACTIVE = {"starting", "running", "waiting_for_user", "stopping"}  # job states that keep the agent on screen
HOSTED_HF_VOICE = "https://hkbax8u9qwedr1uv.endpoints.huggingface.cloud"  # HF-voice load balancer
MASCOTS = ("hug", "mumble", "pip", "hoot")  # default mascots in face/characters.js


def installed_agents() -> list[str]:
    """The coding agents this machine can run (checked once, at startup, without launching any)."""
    try:
        from .jobs import installed_agents as found
    except ImportError:
        return []
    return found()


def agents_note(installed: list[str]) -> str:
    missing = [a for a in AGENTS if a not in installed]
    note = f"Installed coding agents: {', '.join(installed)}."
    if missing:
        note += (f" Not installed on this machine: {', '.join(missing)}. If the user asks for one of these,"
                 " say it isn't installed and offer one that is.")
    return note


class App:
    def __init__(self, url: str, token: str | None, rate: int = 24000, port: int = 8770, jobs=None,
                 echo_cancellation: bool = True, agents: list[str] | None = None):
        self.echo_cancellation = echo_cancellation
        self.agents = installed_agents() if agents is None else agents
        self.inbox = Path(tempfile.mkdtemp(prefix="voice-agent-"))  # copies of files dropped in a plain browser
        self.face = FaceServer(port=port, on_answer=self._answer, on_user=self._user, on_forget=self._forget,
                               on_control=self._control, on_activity=self._activity,
                               on_conversation=self._conversation, upload_dir=self.inbox)
        self.open_window = lambda url, title: webbrowser.open(url)  # main() swaps in a pywebview window
        self.paused = False
        self.mascot = "hug"  # main() sets --mascot; the history window names the agent after it
        self._awake = asyncio.Event()  # set while not paused
        self._awake.set()
        self._main: asyncio.Task | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.tools = Tools()
        self.rate = rate
        self.audio = None
        self.current_job: str | None = None
        self._announced: set[str] = set()  # event ids already queued for speech
        self.user_tools: dict = {}  # name -> user_tools.UserTool, approved and registered
        self._tool_jobs: dict[str, str] = {}  # job id -> the tool it is building
        self._offered: dict[str, str] = {}  # tool name -> digest shown with ADD / DISCARD
        self._reserved: set[str] = set()
        self.history: list[dict] = []  # this run's conversation, for show_history; kept in memory only
        self._speaking: dict | None = None  # the agent reply that "said" deltas are still adding to
        self.session = RealtimeSession(url, token, self.tools, INSTRUCTIONS + "\n" + agents_note(self.agents),
                                       self._play, self._on_voice_event, rate)
        self._add_display_tools()
        self.jobs = self._add_job_tools(jobs)
        self._reserved = set(self.tools.names())  # the user's tools can't take a built-in name
        if self.jobs is not None:
            for tool in user_tools.load_user_tools(user_tools.TOOLS_DIR, self._reserved):
                self._register(tool)

    # --- face ------------------------------------------------------------
    def _play(self, pcm: bytes) -> None:
        if self.audio:
            self.audio.play(pcm)

    def _log(self, who: str, text: str) -> dict | None:
        """One history entry: "you" (spoken), "typed", "agent" or "event"."""
        if not text.strip():
            return None
        entry = {"id": len(self.history), "t": time.time(), "who": who, "text": text}
        self.history.append(entry)
        return entry

    def _on_voice_event(self, kind: str, data) -> None:
        if kind == "barge_in" and self.audio:
            self.audio.clear()
        if kind == "said":
            if self._speaking is None:
                self._speaking = self._log("agent", data)
            else:
                self._speaking["text"] += data
        elif kind in ("heard", "listening", "idle"):
            self._speaking = None  # the next delta starts a new reply
            if kind == "heard":
                self._log("you", data or "")
        msg = {"listening": dict(type="voice", state="listening"), "speaking": dict(type="voice", state="speaking"),
               "idle": dict(type="voice", state="idle"), "said": dict(type="said", text=data)}.get(kind)
        if msg:
            asyncio.create_task(self.face.send(**msg))

    def _level_sender(self, loop: asyncio.AbstractEventLoop):
        last = [0.0]

        def send(v: float) -> None:  # runs on the audio thread; at most 25 updates per second
            now = time.monotonic()
            if now - last[0] >= 0.04:
                last[0] = now
                asyncio.run_coroutine_threadsafe(self.face.send(type="level", value=round(v, 3)), loop)
        return send

    # --- tools -----------------------------------------------------------
    def _add_display_tools(self) -> None:
        async def display(text: str, links: list[dict] | None = None) -> dict:
            await self.face.send(type="bubble", text=text, links=links or [])
            return {"shown": True}

        def open_artifact(target: str) -> dict:
            url = target if "://" in target else "file://" + os.path.abspath(os.path.expanduser(target))
            webbrowser.open(url)
            return {"opened": url}

        self.tools.add("display", "Show text and optional links in the speech bubble.", {
            "type": "object", "required": ["text"], "properties": {
                "text": {"type": "string"},
                "links": {"type": "array", "items": {"type": "object", "properties": {
                    "title": {"type": "string"}, "url": {"type": "string"}}}}}}, display)
        self.tools.add("open_artifact", "Open a URL or a local file/folder for the user.", {
            "type": "object", "required": ["target"], "properties": {"target": {"type": "string"}}}, open_artifact)

        async def screenshot(region: bool = False) -> dict:
            result = await take_screenshot(region)
            await self.face.send(type="attached", paths=result["paths"], kind="shot")
            return result

        self.tools.add("show_history", "Open a window with this conversation so far (what the user said or typed,"
                       " your replies, job news), for when the user wants to read something again.",
                       {"type": "object", "properties": {}}, lambda: self._open_history())
        self.tools.add("pause_assistant", "Pause yourself: stop listening until the user clicks the mascot. Say a short"
                       " goodbye first; the pause starts when you finish speaking.", {"type": "object", "properties": {}},
                       lambda: self._when_quiet({"type": "pause"}))
        self.tools.add("quit_assistant", "Quit the app. If jobs are running the user is asked to confirm in the bubble;"
                       " otherwise it quits when you finish speaking.", {"type": "object", "properties": {}},
                       self._quit_tool)

        self.tools.add("take_screenshot", "Take a screenshot (or let the user pick a region) and return the PNG's path, "
                       "e.g. to show a coding agent what the user sees.", {
            "type": "object", "properties": {"region": {"type": "boolean", "description": "let the user select a region"}}},
            screenshot)

    async def _user(self, text: str, paths: list[str]) -> None:
        """Text the user typed or pasted, and files they dropped, go to the model as the user's own words."""
        files = file_inputs(paths) if paths else {"paths": [], "rejected": []}
        self._log("typed", text + "".join(f"\n[file] {p}" for p in files["paths"]))
        parts = [text] if text else []
        if files["paths"]:
            parts.append(("Attached files" if text else "The user dropped these files; they will say what to do with them")
                         + ":\n" + "\n".join(f"- {p}" for p in files["paths"]))
        for r in files["rejected"]:
            parts.append(f"(could not attach {r['path']}: {r['reason']})")
        if parts:
            await self.session.notify("\n".join(parts), from_user=True)
        if files["paths"]:
            await self.face.send(type="attached", paths=files["paths"], kind="file")

    async def _forget(self, path: str) -> None:
        await self.session.notify(f"The user removed {path} from the context: don't use it any more.", from_user=True)

    def _add_job_tools(self, jobs=None):
        if jobs is None:
            try:
                from .jobs import JobManager
            except ImportError:
                log.warning("voice_agent.jobs not available: job tools disabled")
                return None
            jobs = JobManager()
        job_id = {"type": "string", "description": "Optional; defaults to the current job."}

        async def start_agent(agent: str, task: str, cwd: str | None = None) -> dict:
            if agent not in self.agents:
                return {"error": f"{agent} is not installed on this machine", "installed": self.agents}
            result = await jobs.start_agent(agent, task, cwd=cwd)
            self.current_job = result.get("job_id", self.current_job)
            return result  # the face morphs on the job_started event

        def pick(jid):
            return jid or self.current_job

        async def follow(how: str, text: str, job_id: str | None) -> dict:
            jid = pick(job_id)
            send = getattr(jobs, how, None)
            if send is not None:
                result = await send(jid, text)
            else:  # an older jobs manager: it can only queue, so say so rather than pretend
                result = await jobs.send_followup(jid, text)
                if how == "steer_agent":
                    result = {**result, "note": "steering is not available; queued instead"}
            agent = (await jobs.get_status(jid)).get("agent")
            if agent:
                await self.face.send(type="identity", who=agent)  # the agent is back at work
            return result

        self.tools.add("start_agent", "Start a coding agent on a task in the background. Returns a job id at once.", {
            "type": "object", "required": ["agent", "task"], "properties": {
                "agent": {"type": "string", "enum": AGENTS}, "task": {"type": "string"},
                "cwd": {"type": "string", "description": "Optional working folder."}}}, start_agent)
        self.tools.add("get_status", "Recent progress of a job: state, latest actions, files.", {
            "type": "object", "properties": {"job_id": job_id}}, lambda job_id=None: jobs.get_status(pick(job_id)))
        follow_args = {"type": "object", "required": ["text"], "properties": {"job_id": job_id, "text": {"type": "string"}}}
        self.tools.add("steer_agent", "Deliver an instruction into the job's current turn now (change of direction,"
                       " 'stop doing X', 'actually do Y'). Edits so far are kept.", follow_args,
                       lambda text, job_id=None: follow("steer_agent", text, job_id))
        self.tools.add("queue_followup", "Queue an instruction for after the job's current turn ('also, afterwards...').",
                       follow_args, lambda text, job_id=None: follow("queue_followup", text, job_id))
        self.tools.add("answer_question", "Pass the user's answer to a question a job asked (not a permission request).", {
            "type": "object", "required": ["answers"], "properties": {"job_id": job_id, "answers": {
                "type": "array", "description": "One list of answer strings per question, e.g. [[\"8080\"]].",
                "items": {"type": "array", "items": {"type": "string"}}}}},
            lambda answers, job_id=None: jobs.answer_question(pick(job_id), answers))
        self.tools.add("show_terminal", "Open a read-only window with a job's live activity (messages, tool calls, output).", {
            "type": "object", "properties": {"job_id": job_id}}, lambda job_id=None: self._open_console(pick(job_id)))
        self.tools.add("stop_agent", "Stop a job. Confirm with the user first.", {
            "type": "object", "properties": {"job_id": job_id}}, lambda job_id=None: jobs.stop_agent(pick(job_id)))
        self.tools.add("make_tool", "Have a coding agent build a new tool for you, or change one the user made. Takes about"
                       " a minute; the user then clicks ADD in the bubble.", {
            "type": "object", "required": ["what", "name"], "properties": {
                "what": {"type": "string", "description": "What the tool should do, in the user's words."},
                "name": {"type": "string", "description": "Short lowercase name, e.g. finder. An existing name changes it."}}},
            lambda what, name: self._make_tool(jobs, what, name))
        self.tools.add("list_tools", "The tools the user made, with one line each.", {"type": "object", "properties": {}},
                       lambda: {"tools": [{"name": t.name, "description": t.description} for t in self.user_tools.values()]})
        self.tools.add("remove_tool", "Remove one of the user's tools. Confirm with the user first.", {
            "type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}}, self._remove_tool)
        return jobs

    # --- the user's own tools ------------------------------------------------
    # A job builds or changes a tool in tools/<name>.new/; ADD checks it, records its digest and moves it into
    # place, DISCARD deletes it. Only approved, unchanged tools are ever registered.
    def _register(self, tool) -> None:
        self.user_tools[tool.name] = tool
        self.tools.add(tool.name, tool.description, tool.parameters, lambda **args: user_tools.run_script(tool, args))

    async def _make_tool(self, jobs, what: str, name: str) -> dict:
        name = name.strip().lower()
        if not user_tools.NAME.match(name):
            return {"error": "the name must be lowercase letters, digits or _, e.g. finder"}
        if name in self._reserved:
            return {"error": f"{name} is a built-in tool; pick another name"}
        agent = next((a for a in ("claude", "codex") if a in self.agents), None)
        if agent is None:
            return {"error": "building a tool needs Claude Code or Codex installed"}
        root = user_tools.TOOLS_DIR
        final, new = root / name, root / f"{name}.new"
        shutil.rmtree(new, ignore_errors=True)
        if final.exists():
            shutil.copytree(final, new)
            intro = "Change the tool in this folder for a voice assistant"
        else:
            new.mkdir(parents=True)
            intro = "Build a small tool for a voice assistant"
        result = await jobs.start_agent(agent, TOOL_BRIEF.format(intro=intro, what=what, name=name), cwd=str(new))
        if job := result.get("job_id"):
            self.current_job, self._tool_jobs[job] = job, name
        return {**result, "tool": name, "note": "Say it takes about a minute and that they click ADD when it's ready."}

    async def _tool_ready(self, ev: dict) -> str:
        """A tool job ended: offer the tool with ADD / DISCARD. Returns a note for the spoken announcement."""
        name = self._tool_jobs.pop(ev.get("job_id"), None)
        if name is None:
            return ""
        new = user_tools.TOOLS_DIR / f"{name}.new"
        if ev.get("type") == "job_failed":
            shutil.rmtree(new, ignore_errors=True)
            return f" The {name} tool was not made."
        try:
            tool = user_tools.read_user_tool(new, self._reserved)
            if tool.name != name:
                raise ValueError(f"tool.json names it {tool.name!r}, not {name!r}")
        except ValueError as e:
            await self.face.send(type="bubble", text=f"The {name} tool can't be used: {e}", links=[])
            return f" But the {name} tool can't be used: {e}. Offer to try again."
        self._offered[name] = tool.digest
        await self.face.send(type="bubble", text=f"NEW TOOL: {name.upper()} - {tool.description}", links=[],
                             ask={"action": "tool", "name": name, "yes": "ADD", "no": "DISCARD"})
        return f" It built the {name} tool ({tool.description}). Tell the user to click ADD in the bubble to use it."

    async def _answer_tool(self, name: str, add: bool) -> None:
        """Only the user's click adds a tool: the files must be the ones that were offered."""
        root = user_tools.TOOLS_DIR
        new, offered = root / f"{name}.new", self._offered.pop(name, None)
        if not add or offered is None:
            shutil.rmtree(new, ignore_errors=True)
            await self.face.send(type="bubble", text="Discarded.", links=[])
            return
        try:
            tool = user_tools.read_user_tool(new, self._reserved)
            if tool.digest != offered:
                raise ValueError("it changed after it was shown")
            shutil.rmtree(root / name, ignore_errors=True)
            new.rename(root / name)
            tool = user_tools.read_user_tool(root / name, self._reserved)
            user_tools.approve(root, tool)
        except (ValueError, OSError) as e:
            await self.face.send(type="bubble", text=f"Not added: {e}", links=[])
            return
        self._register(tool)
        await self.session.set_tools()
        self._log("event", f"TOOL {name} - ADDED".upper())
        await self.face.send(type="bubble", text=f"Added {name}.", links=[])
        await self.session.notify(f"The user added the {name} tool ({tool.description}); you can call it now.")

    async def _remove_tool(self, name: str) -> dict:
        if name not in self.user_tools:
            return {"error": f"no tool called {name}", "tools": list(self.user_tools)}
        self.user_tools.pop(name)
        self.tools.remove(name)
        user_tools.forget(user_tools.TOOLS_DIR, name)
        shutil.rmtree(user_tools.TOOLS_DIR / name, ignore_errors=True)
        await self.session.set_tools()
        self._log("event", f"TOOL {name} - REMOVED".upper())
        return {"removed": name}

    SPOKEN = {"job_done": "finished", "job_failed": "failed", "job_waiting": "needs your input"}
    # Allow / Deny in each backend's native schema (see docs/jobs.md)
    ANSWERS = {"claude": ({"decision": "allow"}, {"decision": "deny"}),
               "codex": ({"decision": "accept"}, {"decision": "decline"}),
               "opencode": ({"reply": "once"}, {"reply": "reject"})}

    async def _answer(self, job_id: str, request_id: str, allow: bool) -> None:
        """Only the user's click answers a permission request, never the voice model."""
        agent = (await self.jobs.get_status(job_id)).get("agent", "claude")
        yes, no = self.ANSWERS.get(agent, self.ANSWERS["claude"])
        await self.jobs.respond_to_request(job_id, request_id, yes if allow else no)
        await self.face.send(type="bubble", text="Allowed." if allow else "Denied.", links=[])

    async def _ask(self, ev: dict) -> None:
        req = ev.get("request") or {}
        if req.get("method") != "permission":
            return
        inp = req.get("input") or {}
        detail = inp.get("command") or inp.get("file_path") or (json.dumps(inp)[:160] if inp else "")
        await self.face.send(type="bubble", text=f"{ev.get('message', 'Allow?')} {detail}".strip(), links=[],
                             ask={"job_id": ev["job_id"], "request_id": req["id"]})

    async def _announce(self, ev: dict, note: str = "") -> None:
        """Queue a job event for speech once; acknowledge it to the job manager when delivered."""
        eid = ev.get("event_id")
        if ev.get("type") not in self.SPOKEN or eid in self._announced:
            return
        self._announced.add(eid)
        text = f"{ev.get('agent', 'The agent')} job {ev.get('job_id')} {self.SPOKEN[ev['type']]}: {ev.get('message', '')}{note}"
        pending = lambda: any(p.get("event_id") == eid for p in self.jobs.pending_notifications())
        await self.session.notify(text, on_delivered=(lambda: self.jobs.acknowledge(eid)) if eid else None,
                                  still_relevant=pending if eid else (lambda: True))

    # --- pause and quit (the page's right-click / Esc menu) -----------------
    async def _mic(self, pcm: bytes) -> None:
        if not self.paused:
            await self.session.send_audio(pcm)

    async def _control(self, msg: dict) -> None:
        if msg["type"] == "pause" and not self.paused:
            self.paused = True
            self._awake.clear()
            if self.audio:
                self.audio.clear()
            if self.session.ws is not None:
                await self.session.ws.close()  # job news waits; it is announced again on resume
        elif msg["type"] == "resume" and self.paused:
            self.paused = False
            self._awake.set()
        elif msg["type"] == "console" and self.current_job:
            await self._open_console(self.current_job)
        elif msg["type"] == "tool" and msg.get("name"):
            await self._answer_tool(msg["name"], bool(msg.get("add")))
        elif msg["type"] == "history":
            await self._open_history()
        elif msg["type"] == "quit":
            running = []
            if self.jobs is not None:
                running = [j for j in (await self.jobs.get_status()).get("jobs", []) if j.get("state") in ACTIVE]
            if running and not msg.get("confirm"):
                n = len(running)
                await self.face.send(type="bubble", text=f"{n} job{'s are' if n > 1 else ' is'} still running. Quit and stop "
                                     f"{'them' if n > 1 else 'it'}?", links=[],
                                     ask={"action": "quit", "yes": "STOP AND QUIT", "no": "CANCEL"})
            elif self._main:
                self._main.cancel()  # run() stops the jobs (their sessions are saved) and the face server

    async def _running_jobs(self) -> list[dict]:
        if self.jobs is None:
            return []
        return [j for j in (await self.jobs.get_status()).get("jobs", []) if j.get("state") in ACTIVE]

    async def _quit_tool(self) -> dict:
        if running := await self._running_jobs():
            await self._control({"type": "quit"})  # shows STOP AND QUIT / CANCEL in the bubble
            return {"asked": True, "running_jobs": len(running), "note": "ask the user to confirm in the bubble"}
        return self._when_quiet({"type": "quit", "confirm": True})

    def _when_quiet(self, msg: dict) -> dict:
        """Act once the reply to this tool call has been spoken, so a pause or quit doesn't cut it off."""
        async def later():
            await asyncio.sleep(1.0)  # the reply to the tool result starts
            for _ in range(150):  # at most 15 s
                if not self.session.responding and not (self.audio and self.audio._buf):
                    break
                await asyncio.sleep(0.1)
            if msg["type"] == "pause":
                await self.face.send(type="paused")  # the page shows it and sends {"type": "pause"} back
                await self._control(msg)
            else:
                await self._control(msg)
        asyncio.create_task(later())
        return {"ok": True, "when": "after you finish speaking"}

    # --- history -------------------------------------------------------------
    async def _open_history(self) -> dict:
        self.open_window(f"{self.face.url}history?mascot={self.mascot}", "Conversation")
        return {"opened": "history", "entries": len(self.history)}

    async def _conversation(self, after: int | None) -> dict:
        """Entries from ``after`` on; the last one is sent again, since a reply can still be growing."""
        start = max(0, (after or 0) - 1)
        return {"entries": self.history[start:], "next": len(self.history),
                "paused": self.paused}

    # --- the read-only console ----------------------------------------------
    async def _open_console(self, job_id: str | None) -> dict:
        if not job_id or self.jobs is None:
            return {"error": "No job to show"}
        agent = (await self.jobs.get_status(job_id)).get("agent", "agent")
        self.open_window(f"{self.face.url}console?job={job_id}", f"{agent} - {job_id}")
        return {"opened": job_id}

    async def _activity(self, job_id: str, after: int | None) -> dict:
        if self.jobs is None:
            raise ValueError("No jobs")
        return await self.jobs.activity(job_id, after)  # read only: never touches job control or voice events

    async def _forward_job_events(self) -> None:
        while True:
            ev = await self.jobs.events.get()
            label = {"job_started": "STARTED", "job_waiting": "NEEDS YOUR INPUT", "job_done": "FINISHED",
                     "job_failed": "FAILED"}.get(ev.get("type"))
            if label:
                self._log("event", f"JOB {ev.get('job_id', '')} - {ev.get('agent', '')} - {label}".upper())
            if ev.get("type") == "job_started":
                await self.face.send(type="identity", who=ev.get("agent", "default"))
            if ev.get("type") == "job_waiting":
                await self._ask(ev)
            note = ""
            if ev.get("type") in ("job_done", "job_failed"):
                await self._home_unless_busy(ev.get("job_id"))
                note = await self._tool_ready(ev)
            await self._announce(ev, note)

    async def _home_unless_busy(self, finished: str | None) -> None:
        """At the end of an agent's turn, turn back into the default mascot, or into another agent still at work."""
        jobs = (await self.jobs.get_status()).get("jobs", [])
        busy = [j for j in jobs if j.get("job_id") != finished and j.get("state") in ACTIVE]
        await self.face.send(type="identity", who=busy[-1]["agent"] if busy else "default")

    # --- run -------------------------------------------------------------
    async def run(self, ready: threading.Event | None = None) -> None:
        from .audio import Audio

        self.loop = asyncio.get_running_loop()
        await self.face.start()
        await self.face.send(type="identity", who="default")
        if ready:
            ready.set()
        self._main = asyncio.current_task()
        self.audio = Audio(self.rate, self._mic, self._level_sender(asyncio.get_running_loop()),
                           echo_cancellation=self.echo_cancellation)
        tasks = [asyncio.create_task(self.audio.run())]
        if self.jobs is not None:
            tasks.append(asyncio.create_task(self._forward_job_events()))
        try:
            while True:  # keep the conversation alive across disconnects; jobs keep running
                if self.jobs is not None:  # results not yet delivered, including ones from before a drop
                    self.session.pending_notes.clear()
                    self._announced.clear()
                    for ev in self.jobs.pending_notifications():
                        await self._announce(ev)
                await self._awake.wait()  # paused: no voice session at all until the user wakes the mascot
                try:
                    await self.session.run()
                except Exception as e:
                    log.warning("voice connection lost (%s); reconnecting", e)
                if not self.paused:
                    await asyncio.sleep(2)
        finally:
            for t in tasks:
                t.cancel()
            if self.jobs is not None:
                await self.jobs.close()
            await self.face.stop()


def hf_token() -> str | None:
    """$HF_TOKEN, else the token saved by `hf auth login`."""
    if os.environ.get("HF_TOKEN"):
        return os.environ["HF_TOKEN"]
    path = os.path.join(os.environ.get("HF_HOME", os.path.expanduser("~/.cache/huggingface")), "token")
    return open(path).read().strip() if os.path.exists(path) else None


def bottom_right(webview, w: int, h: int, margin: int = 16, dock: int = 72) -> tuple[int | None, int | None]:
    """Top-left corner that puts the window in the bottom right of the main screen, clear of the Dock."""
    try:
        screen = webview.screens[0]
        return screen.width - w - margin, screen.height - h - dock
    except Exception:  # no screen info: let the OS place it
        return None, None


def main() -> None:
    p = argparse.ArgumentParser(description="Local voice agent for coding agents.")
    p.add_argument("--url", default=os.environ.get("HF_VOICE_URL", HOSTED_HF_VOICE),
                   help="hosted HF-voice load balancer (https://…) or a direct ws(s)://…/v1/realtime URL; or $HF_VOICE_URL")
    p.add_argument("--rate", type=int, default=24000, help="PCM16 sample rate (the Realtime default is 24 kHz)")
    p.add_argument("--port", type=int, default=8770, help="local port for the face page")
    p.add_argument("--no-window", action="store_true", help="open the face in the browser instead of a floating window")
    p.add_argument("--size", type=float, default=1.0, help="scale of the mascot and its window, e.g. 0.7 or 1.5")
    p.add_argument("--mascot", default="hug", choices=MASCOTS, help="the default mascot")
    p.add_argument("--keyboard", action="store_true", help="show a small keyboard key on the mascot (typing works anyway)")
    p.add_argument("--no-echo-cancellation", action="store_true", help="turn off echo cancellation (use headphones)")
    a = p.parse_args()
    if not 0.3 <= a.size <= 4:
        p.error("--size must be between 0.3 and 4")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
    app = App(a.url, hf_token(), a.rate, a.port, echo_cancellation=not a.no_echo_cancellation)
    app.mascot = a.mascot

    try:
        import webview
    except ImportError:
        webview = None
    page = f"{app.face.url}?size={a.size:g}&mascot={a.mascot}" + ("&keyboard=1" if a.keyboard else "")
    if a.no_window or webview is None:
        threading.Timer(1.0, webbrowser.open, [page]).start()
        with contextlib.suppress(asyncio.CancelledError):  # QUIT in the menu ends run()
            asyncio.run(app.run())
        return

    # pywebview must own the main thread; the voice loop runs in a second one.
    ready = threading.Event()
    def open_console(url: str, title: str) -> None:  # a second window, beside the mascot; closing it leaves the job
        webview.create_window(title, url, width=640, height=420, x=max(0, x - 660), y=max(0, y), on_top=True)

    app.open_window = open_console

    def voice() -> None:
        with contextlib.suppress(asyncio.CancelledError):
            asyncio.run(app.run(ready))
        for w in list(webview.windows):  # QUIT in the menu: the window goes too, which ends webview.start()
            w.destroy()

    threading.Thread(target=voice, daemon=True).start()
    ready.wait(10)
    w, h = round(340 * a.size), round(440 * a.size)  # room for your bubble above the agent's
    x, y = bottom_right(webview, w, h)
    api = WindowApi()
    window = webview.create_window("Voice Agent", page, width=w, height=h, x=x, y=y, frameless=True, easy_drag=False,
                                   on_top=True, transparent=True, background_color="#000000", js_api=api)
    api._window = window

    def on_drop(event: dict) -> None:  # pywebview adds the real path of each dropped file
        paths = [f["pywebviewFullPath"] for f in event.get("dataTransfer", {}).get("files", []) if f.get("pywebviewFullPath")]
        if paths and app.loop:
            asyncio.run_coroutine_threadsafe(app.face.send(type="files", paths=paths), app.loop)

    def on_loaded() -> None:
        from webview.dom import DOMEventHandler
        window.dom.document.events.drop += DOMEventHandler(on_drop, prevent_default=True, stop_propagation=True)
        api.focus_window()

    window.events.loaded += on_loaded
    webview.start()


class WindowApi:
    """Called from the page: the mascot moves its own window while it is dragged (so it can animate),
    and says where its visible parts are, so the rest of the window lets clicks through."""

    def __init__(self):
        self._window = None
        self._rects: list[list[float]] = []
        self._watching = False

    def window_position(self) -> list[int]:
        return [self._window.x, self._window.y]

    def move_window(self, x: float, y: float) -> None:
        self._window.move(int(x), int(y))

    def focus_window(self) -> None:
        """macOS: make the page the key responder so typing reaches it (no error beep), and stop the
        system dragging the transparent window by its background, which hides the drag from the page."""
        if sys.platform != "darwin":
            return
        import AppKit
        from PyObjCTools import AppHelper
        from webview.platforms.cocoa import BrowserView

        def focus():
            native = self._window.native
            native.setMovableByWindowBackground_(False)
            AppKit.NSApp.activateIgnoringOtherApps_(True)
            native.makeKeyAndOrderFront_(None)
            native.makeFirstResponder_(BrowserView.instances[self._window.uid].webview)

        AppHelper.callAfter(focus)

    def set_hit_rects(self, rects: list[list[float]]) -> None:
        """The page's visible parts, [x, y, w, h] in window points from the top left. On macOS, clicks anywhere
        else in the transparent window go through to whatever is behind it."""
        self._rects = rects
        if sys.platform == "darwin" and not self._watching:
            self._watching = True
            threading.Thread(target=self._click_through, daemon=True).start()

    def _click_through(self) -> None:
        import AppKit
        from PyObjCTools import AppHelper
        state = {"ignoring": None}

        def check():  # on the main thread
            native = self._window.native
            if native is None or AppKit.NSEvent.pressedMouseButtons():  # never switch in the middle of a drag
                return
            f, m = native.frame(), AppKit.NSEvent.mouseLocation()
            x, y = m.x - f.origin.x, f.origin.y + f.size.height - m.y
            ignore = not any(rx <= x <= rx + rw and ry <= y <= ry + rh for rx, ry, rw, rh in self._rects)
            if ignore != state["ignoring"]:
                native.setIgnoresMouseEvents_(ignore)
                state["ignoring"] = ignore

        while True:  # the page can't see the mouse once the window ignores it, so poll natively
            time.sleep(0.05)
            AppHelper.callAfter(check)


if __name__ == "__main__":
    main()
