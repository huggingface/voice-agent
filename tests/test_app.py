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
