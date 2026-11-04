"""Which agents the voice model is offered, and which mascot the face shows when a turn ends."""

import asyncio

from voice_agent.app import App, installed_agents


class FakeJobs:
    def __init__(self, jobs):
        self.jobs = jobs

    async def get_status(self, job_id=None):
        return {"jobs": self.jobs}

    async def start_agent(self, agent, task, cwd=None):
        raise AssertionError("must not start an agent that isn't installed")


def test_agents_and_turn_end():
    assert installed_agents(lambda cmd: "/usr/bin/codex" if cmd == "codex" else None) == ["claude", "codex"]

    async def run():
        jobs = FakeJobs([{"job_id": "a", "agent": "claude", "state": "completed"},
                         {"job_id": "b", "agent": "codex", "state": "running"}])
        app = App("ws://unused", None, jobs=jobs, agents=["claude"])
        assert "Not installed on this machine: codex, opencode" in app.session.instructions
        sent = []

        async def send(**msg):
            sent.append(msg["who"])
        app.face.send = send
        assert "error" in await app.tools.call("start_agent", {"agent": "codex", "task": "x"})
        await app._home_unless_busy("a")   # codex still works: show codex
        jobs.jobs[1]["state"] = "completed"
        await app._home_unless_busy("a")   # nothing at work: back to the default mascot
        assert sent == ["codex", "default"]

    asyncio.run(run())
