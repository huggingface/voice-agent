"""Which agents the voice model is offered, which mascot shows when a turn ends, and quitting with jobs running."""

import asyncio

from voice_agent.app import App


class FakeJobs:
    def __init__(self, jobs):
        self.jobs = jobs

    async def get_status(self, job_id=None):
        return {"jobs": self.jobs}

    async def answer_question(self, job_id, answers):
        return {"answered": answers}

    async def start_agent(self, agent, task, cwd=None):
        raise AssertionError("must not start an agent that isn't installed")


class SteeringJobs(FakeJobs):
    async def steer_agent(self, job_id, text):
        return {"job_id": job_id, "delivery": "steered"}

    async def queue_followup(self, job_id, text):
        return {"job_id": job_id, "delivery": "queued"}


class OldJobs(FakeJobs):  # a manager from before steering: only send_followup
    async def send_followup(self, job_id, text):
        return {"job_id": job_id, "delivery": "queued"}


def test_steer_and_queue():
    async def run():
        for jobs, steered in ((SteeringJobs([]), "steered"), (OldJobs([]), "queued")):
            app = App("ws://unused", None, jobs=jobs, agents=["claude"])
            app.current_job = "b"
            app.face.send = lambda **msg: asyncio.sleep(0)
            result = await app.tools.call("steer_agent", {"text": "use blue instead"})
            assert (result["job_id"], result["delivery"]) == ("b", steered)
            assert ("note" in result) == (steered == "queued")  # never claims a steer it didn't do
            result = await app.tools.call("queue_followup", {"text": "then add tests", "job_id": "c"})
            assert result == {"job_id": "c", "delivery": "queued"}
            assert "send_followup" not in [t["name"] for t in app.tools.schemas()]
    asyncio.run(run())


def test_agents_and_turn_end():
    async def run():
        jobs = FakeJobs([{"job_id": "a", "agent": "claude", "state": "completed"},
                         {"job_id": "b", "agent": "codex", "state": "running"}])
        app = App("ws://unused", None, jobs=jobs, agents=["claude"])
        assert "Not installed on this machine: codex, opencode" in app.session.instructions
        sent = []

        async def send(**msg):
            sent.append(msg.get("who") or msg)
        app.face.send = send
        assert "error" in await app.tools.call("start_agent", {"agent": "codex", "task": "x"})
        assert await app.tools.call("answer_question", {"job_id": "b", "answers": [["8080"]]}) == {"answered": [["8080"]]}
        await app._home_unless_busy("a")   # codex still works: show codex
        jobs.jobs[1]["state"] = "completed"
        await app._home_unless_busy("a")   # nothing at work: back to the default mascot
        assert sent == ["codex", "default"]

        jobs.jobs[1]["state"] = "running"
        app._main = asyncio.create_task(asyncio.sleep(60))
        await app._control({"type": "quit"})                  # a job is running: ask first
        assert sent[-1]["ask"]["action"] == "quit" and not app._main.cancelled()
        await app._control({"type": "quit", "confirm": True})  # STOP AND QUIT
        await asyncio.sleep(0)
        assert app._main.cancelled()

    asyncio.run(run())


def test_history_pause_and_quit():
    async def run():
        jobs = FakeJobs([{"job_id": "b", "agent": "codex", "state": "running"}])
        app = App("ws://unused", None, jobs=jobs, agents=["claude"])
        sent = []

        async def send(**msg):
            sent.append(msg)
        app.face.send = send
        app._on_voice_event("heard", "make me a website")
        app._on_voice_event("said", "Sure, ")
        app._on_voice_event("said", "starting now.")
        app._on_voice_event("idle", None)
        app._on_voice_event("said", "It's done.")
        await app._user("use blue", [])
        got = await app._conversation(None)
        assert [(e["who"], e["text"]) for e in got["entries"]] == [
            ("you", "make me a website"), ("agent", "Sure, starting now."), ("agent", "It's done."), ("typed", "use blue")]
        assert [e["id"] for e in (await app._conversation(got["next"]))["entries"]] == [3]  # the last one comes again

        assert (await app.tools.call("quit_assistant", {}))["asked"]  # codex still runs: ask first
        assert sent[-1]["ask"]["action"] == "quit"
        app.session.responding = False
        await app.tools.call("pause_assistant", {})
        assert not app.paused
        await asyncio.sleep(1.3)  # after the spoken reply
        assert app.paused and {"type": "paused"} in sent
    asyncio.run(run())


def test_make_add_and_remove_a_tool(tmp_path, monkeypatch):
    """make_tool starts a job in tools/<name>.new; ADD checks it, moves it into place and registers it."""
    import hashlib
    import json
    import re
    from types import SimpleNamespace

    import voice_agent.tools as ut

    def read(folder, reserved):  # a stand-in for tools.read_user_tool
        meta = json.loads((folder / "tool.json").read_text())
        if meta["name"] in reserved:
            raise ValueError("built-in name")
        digest = hashlib.sha256(b"".join(p.read_bytes() for p in sorted(folder.iterdir()))).hexdigest()
        return SimpleNamespace(name=meta["name"], description=meta["description"], parameters=meta["parameters"],
                               folder=folder, run=meta["run"], digest=digest)

    approved = {}
    monkeypatch.setattr(ut, "TOOLS_DIR", tmp_path, raising=False)
    monkeypatch.setattr(ut, "NAME", re.compile(r"^[a-z][a-z0-9_]{1,30}$"), raising=False)
    monkeypatch.setattr(ut, "read_user_tool", read, raising=False)
    monkeypatch.setattr(ut, "load_user_tools", lambda root, reserved: [], raising=False)
    monkeypatch.setattr(ut, "approve", lambda root, tool: approved.update({tool.name: tool.digest}), raising=False)
    monkeypatch.setattr(ut, "forget", lambda root, name: approved.pop(name, None), raising=False)

    async def run_script(tool, args, timeout=20):
        return {"ran": tool.name, "args": args}
    monkeypatch.setattr(ut, "run_script", run_script, raising=False)

    class BuildingJobs(FakeJobs):
        async def start_agent(self, agent, task, cwd=None):
            self.task, self.cwd = task, cwd
            return {"job_id": "t1"}

    async def run():
        jobs = BuildingJobs([])
        app = App("ws://unused", None, jobs=jobs, agents=["claude"])
        sent, notes, updates = [], [], []
        app.face.send = lambda **msg: sent.append(msg) or asyncio.sleep(0)
        app.session.set_tools = lambda: updates.append(app.tools.names()) or asyncio.sleep(0)
        app.session.notify = lambda text, **kw: notes.append(text) or asyncio.sleep(0)

        assert "error" in await app.tools.call("make_tool", {"what": "x", "name": "start_agent"})
        assert "error" in await app.tools.call("make_tool", {"what": "x", "name": "Bad Name"})
        result = await app.tools.call("make_tool", {"what": "open folders in Finder", "name": "finder"})
        assert result["tool"] == "finder" and jobs.cwd == str(tmp_path / "finder.new")
        assert "open folders in Finder" in jobs.task and '"name": "finder"' in jobs.task

        # the job writes the tool; when it is done the bubble offers it
        new = tmp_path / "finder.new"
        (new / "tool.json").write_text(json.dumps({"name": "finder", "description": "Opens a folder in Finder",
                                                   "parameters": {"type": "object", "properties": {}}, "run": ["./run"]}))
        (new / "run").write_text("#!/bin/sh\necho '{}'\n")
        note = await app._tool_ready({"type": "job_done", "job_id": "t1"})
        assert "click ADD" in note and sent[-1]["ask"] == {"action": "tool", "name": "finder", "yes": "ADD", "no": "DISCARD"}
        assert "finder" not in app.tools.names()  # not before the click

        # ADD: moved into place, approved, registered, sent to the session, callable
        await app._control({"type": "tool", "name": "finder", "add": True})
        assert (tmp_path / "finder" / "run").exists() and not new.exists() and "finder" in approved
        assert "finder" in updates[-1] and "finder tool" in notes[-1]
        assert await app.tools.call("finder", {"path": "~"}) == {"ran": "finder", "args": {"path": "~"}}
        assert (await app.tools.call("list_tools", {}))["tools"][0]["name"] == "finder"

        # a change offered but then edited before ADD is refused
        await app.tools.call("make_tool", {"what": "also reveal files", "name": "finder"})
        assert (new / "run").exists()  # a copy of the current tool to change
        await app._tool_ready({"type": "job_done", "job_id": "t1"})
        (new / "run").write_text("#!/bin/sh\necho changed\n")
        await app._control({"type": "tool", "name": "finder", "add": True})
        assert sent[-1]["text"].startswith("Not added") and (tmp_path / "finder" / "run").read_text().endswith("'{}'\n")

        await app.tools.call("remove_tool", {"name": "finder"})
        assert "finder" not in app.tools.names() and not (tmp_path / "finder").exists() and "finder" not in approved

    asyncio.run(run())
