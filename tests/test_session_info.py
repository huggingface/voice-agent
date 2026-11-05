"""Native IDs survive restart and remain shell-safe when copied; no CLI is run."""

import asyncio
import shlex

from voice_agent.jobs import JobManager


def test_native_session_ids_and_resume_commands(tmp_path):
    async def run():
        class Agent:
            def __init__(self, session_id):
                self.session_id = session_id
                self.release, self.ready, self.finish = asyncio.Event(), asyncio.Event(), asyncio.Event()

            async def run(self, prompt, cwd, session_id, emit):
                await self.release.wait()
                await emit("job_progress", "Connected", session_id=self.session_id)
                self.ready.set()
                await self.finish.wait()
                return {"state": "completed", "message": "Done", "session_id": self.session_id}

            async def close(self):
                pass

        native_id = "native's-id; $(touch never-execute)"
        for name, args in [("claude", ["claude", "--resume"]), ("codex", ["codex", "resume"])]:
            agent = Agent(native_id)
            root = tmp_path / name
            jobs = JobManager(root, backends={name: lambda: agent})
            cwd = tmp_path / "site's folder; $(touch never-execute)"
            job = await jobs.start_agent(name, "build", cwd=str(cwd))
            jid = job["job_id"]
            early = await jobs.activity(jid)
            assert early["session_id"] is None and early["resume_command"] is None
            agent.release.set()
            await asyncio.wait_for(agent.ready.wait(), 2)
            info = await jobs.activity(jid)
            assert info["job_id"] == jid and info["session_id"] == native_id != jid
            command = info["resume_command"]
            assert shlex.split(command) == ["cd", "--", str(cwd.resolve()), "&&", *args, native_id]
            status = await jobs.get_status(jid)
            assert status["session_id"] == native_id and status["resume_command"] == command
            assert (await jobs.get_status())["jobs"][0]["resume_command"] == command
            agent.finish.set()
            await asyncio.wait_for(jobs._tasks[jid], 2)
            await jobs.close()
            restored = JobManager(root, backends={})
            assert (await restored.activity(jid))["resume_command"] == command
            await restored.close()

    asyncio.run(run())
