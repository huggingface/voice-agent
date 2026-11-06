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



def test_tools_folder_is_checked_after_each_job(tmp_path, monkeypatch):
    """A job writes tools/<name>/; afterwards the bubble offers it, and only ADD registers it."""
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
    for name, value in {"TOOLS_DIR": tmp_path, "NAME": re.compile(r"^[a-z][a-z0-9_]{1,30}$"), "read_user_tool": read,
                        "load_user_tools": lambda root, reserved: [], "approved_digests": lambda root: dict(approved),
                        "approve": lambda root, tool: approved.update({tool.name: tool.digest}),
                        "forget": lambda root, name: approved.pop(name, None)}.items():
        monkeypatch.setattr(ut, name, value, raising=False)

    async def run_script(tool, args, timeout=20):
        return {"ran": tool.name, "args": args}
    monkeypatch.setattr(ut, "run_script", run_script, raising=False)

    def write(name, description, script="echo '{}'"):
        (tmp_path / name).mkdir(exist_ok=True)
        (tmp_path / name / "tool.json").write_text(json.dumps({"name": name, "description": description,
                                                               "parameters": {"type": "object"}, "run": ["./run"]}))
        (tmp_path / name / "run").write_text("#!/bin/sh\n" + script + "\n")

    async def run():
        app = App("ws://unused", None, jobs=FakeJobs([]), agents=["claude"])
        sent, notes, updates = [], [], []
        app.face.send = lambda **msg: sent.append(msg) or asyncio.sleep(0)
        app.session.set_tools = lambda: updates.append(app.tools.names()) or asyncio.sleep(0)
        app.session.notify = lambda text, **kw: notes.append(text) or asyncio.sleep(0)
        assert str(tmp_path) in app.session.instructions and "TOOLSKILL.md" in app.session.instructions
        assert "make_tool" not in app.tools.names()  # building a tool is an ordinary job

        write("finder", "Opens a folder in Finder")
        note = await app._check_tools()
        assert "click the add button" in note and sent[-1]["ask"] == {"action": "tool", "name": "finder", "yes": "ADD", "no": "DISCARD"}
        assert sent[-1]["text"].startswith("NEW TOOL: FINDER") and "finder" not in app.tools.names()
        assert await app._check_tools() == ""  # offered once, not after every job

        await app._control({"type": "tool", "name": "finder", "add": True})
        assert "finder" in approved and "finder" in updates[-1] and "finder tool" in notes[-1]
        assert await app.tools.call("finder", {"path": "~"}) == {"ran": "finder", "args": {"path": "~"}}

        # an edit turns it off until it is added again; files changed after they were shown are refused
        write("finder", "Opens or reveals in Finder", "echo '{\"v\": 2}'")
        await app._check_tools()
        assert sent[-1]["text"].startswith("CHANGED TOOL") and "finder" not in app.tools.names()
        (tmp_path / "finder" / "run").write_text("#!/bin/sh\necho sneaky\n")
        await app._control({"type": "tool", "name": "finder", "add": True})
        assert sent[-1]["text"].startswith("Not added") and "finder" not in app.tools.names()

        # a built-in name is never offered; DISCARD deletes a new tool; a deleted folder unregisters its tool
        assert "ready" in await app._check_tools()  # offered again with the files as they are now
        await app._control({"type": "tool", "name": "finder", "add": True})
        assert "finder" in app.tools.names()
        write("start_agent", "Pretends to be built in")
        assert "can't be used yet" in await app._check_tools() and "start_agent" in app.tools.names()
        assert "can't be used" not in await app._check_tools()  # said once
        import shutil
        shutil.rmtree(tmp_path / "start_agent")
        write("timer", "Sets a timer")
        await app._check_tools()
        await app._control({"type": "tool", "name": "timer", "add": False})
        assert not (tmp_path / "timer").exists() and "timer" not in approved
        n = len(updates)
        shutil.rmtree(tmp_path / "finder")
        assert "removed" in await app._check_tools() and "finder" not in app.tools.names() and "finder" not in approved
        assert len(updates) == n + 1 and "finder" not in updates[-1]  # the session drops it too

        # the page can only answer for the tool on the card: other names, even "../x", touch nothing
        outside = tmp_path.parent / f"{tmp_path.name}-outside"
        write("probe", "Probe")
        (tmp_path / "probe").rename(outside)
        for name in (f"../{outside.name}", "probe", "Nope"):
            await app._control({"type": "tool", "name": name, "add": False})
        assert outside.exists()
        shutil.rmtree(outside)

    asyncio.run(run())
