"""Three offline smoke checks; no model, mic or hosted endpoint is contacted."""

import asyncio
import tempfile
import unittest
from pathlib import Path

from voice_agent.jobs import JobManager
from voice_agent.jobs.backends import workspace_edit_hook


class FakeAgent:
    def __init__(self):
        self.turns = []
        self.started = asyncio.Event()
        self.finish = asyncio.Event()
        self.closed = False

    async def run(self, prompt, cwd, session_id, emit):
        self.turns.append((prompt, session_id))
        await emit("job_progress", "Editing the website", session_id="fake-session")
        self.started.set()
        if prompt == "fail":
            raise RuntimeError("Backend unavailable")
        if prompt == "ask":
            await emit("job_waiting", "Allow the command?", request={"id": "r1"})
        await self.finish.wait()
        return {"message": f"Finished {prompt}", "state": "completed", "session_id": "fake-session"}

    async def respond(self, request_id, response):
        self.finish.set()

    async def interrupt(self):
        self.finish.set()

    async def close(self):
        self.closed = True


async def wait_for(manager, kind):
    async with asyncio.timeout(2):
        while True:
            event = await manager.events.get()
            if event["type"] == kind:
                return event


class JobSmokeTests(unittest.IsolatedAsyncioTestCase):
    async def test_workspace_edit_permissions(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "job"
            root.mkdir()
            outside = Path(folder) / "job-other"
            outside.mkdir()
            (root / "escape").symlink_to(outside, target_is_directory=True)
            hook = workspace_edit_hook(str(root))
            for tool in ["Write", "Edit"]:
                result = await hook({"tool_name": tool, "tool_input": {
                    "file_path": str(root / "site" / "index.html")}}, None, None)
                self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "allow")
            for path in [outside / "index.html", root / "escape" / "index.html",
                         root / ".." / "job-other" / "index.html", Path("index.html")]:
                result = await hook({"tool_name": "Write", "tool_input": {
                    "file_path": str(path)}}, None, None)
                self.assertEqual(result, {})
            self.assertEqual(await hook({"tool_name": "Bash", "tool_input": {
                "file_path": str(root / "index.html"), "command": "touch index.html"}}, None, None), {})

    async def test_background_followup_and_reconnect(self):
        with tempfile.TemporaryDirectory() as root:
            backend = FakeAgent()
            manager = JobManager(root, backends={"fake": lambda: backend})
            self.addAsyncCleanup(manager.close)
            job = await manager.start_agent("fake", "build")
            await asyncio.wait_for(backend.started.wait(), 2)
            self.assertEqual((await manager.get_status(job["job_id"]))["state"], "running")
            self.assertEqual((await manager.send_followup(job["job_id"], "use blue"))["delivery"], "queued")
            backend.finish.set()
            event = await wait_for(manager, "job_done")
            self.assertEqual(backend.turns, [("build", None), ("use blue", "fake-session")])
            # One notification for the whole queued task, persisted until delivery.
            self.assertEqual(len(manager.pending_notifications()), 1)
            await manager.close()
            restored = JobManager(root, backends={"fake": FakeAgent})
            self.assertEqual(restored.pending_notifications()[0]["event_id"], event["event_id"])
            restored.acknowledge(event["event_id"])
            self.assertEqual(JobManager(root).pending_notifications(), [])
            await restored.close()

    async def test_stop_discards_queued_work(self):
        with tempfile.TemporaryDirectory() as root:
            backend = FakeAgent()
            manager = JobManager(root, backends={"fake": lambda: backend})
            self.addAsyncCleanup(manager.close)
            job = await manager.start_agent("fake", "build")
            await asyncio.wait_for(backend.started.wait(), 2)
            await manager.send_followup(job["job_id"], "must not run")
            self.assertEqual((await manager.stop_agent(job["job_id"]))["state"], "stopped")
            self.assertEqual(len(backend.turns), 1)
            self.assertTrue(backend.closed)
            self.assertEqual(manager.pending_notifications(), [])

    async def test_request_answer_and_failure(self):
        with tempfile.TemporaryDirectory() as root:
            manager = JobManager(root, backends={"fake": FakeAgent})
            self.addAsyncCleanup(manager.close)
            job = await manager.start_agent("fake", "ask")
            waiting = await wait_for(manager, "job_waiting")
            self.assertEqual((await manager.get_status(job["job_id"]))["state"], "waiting_for_user")
            manager.acknowledge(waiting["event_id"])  # Spoken is not answered.
            await manager.respond_to_request(job["job_id"], "r1", {"decision": "deny"})
            await wait_for(manager, "job_done")
            self.assertEqual([event["type"] for event in manager.pending_notifications()], ["job_done"])
            bad = await manager.start_agent("fake", "fail")
            event = await wait_for(manager, "job_failed")
            self.assertEqual(event["job_id"], bad["job_id"])
            self.assertEqual((await manager.get_status(bad["job_id"]))["state"], "failed")


if __name__ == "__main__":
    unittest.main()
