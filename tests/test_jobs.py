"""Five offline smoke checks; no model, mic or hosted endpoint is contacted."""

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock, patch
import tempfile
import unittest
from pathlib import Path

from voice_agent.jobs import JobManager, installed_agents
from voice_agent.jobs.backends import ClaudeBackend, CodexBackend, HermesBackend, OpenCodeBackend


class FakeAgent:
    def __init__(self):
        self.turns = []
        self.started = asyncio.Event()
        self.finish = asyncio.Event()
        self.closed = False
        self.answers = []

    async def run(self, prompt, cwd, session_id, emit):
        self.turns.append((prompt, session_id))
        await emit("job_progress", "Editing the website", session_id="fake-session")
        self.started.set()
        if prompt == "fail":
            raise RuntimeError("Backend unavailable")
        if prompt == "ask":
            await emit("job_waiting", "Allow the command?", request={"id": "r1", "method": "permission"})
        if prompt in {"question", "codex-question"}:
            method = "question" if prompt == "question" else "item/tool/requestUserInput"
            await emit("job_waiting", "Which port?", request={"id": "q1", "method": method,
                       "params": {"questions": [{"id": "port", "question": "Which port?"}]}})
        await self.finish.wait()
        return {"message": f"Finished {prompt}", "state": "completed", "session_id": "fake-session"}

    async def respond(self, request_id, response):
        self.answers.append((request_id, response))
        self.finish.set()
        await asyncio.sleep(0)  # The native turn can finish before its reply RPC.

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
    async def test_auto_permissions_and_user_questions(self):
        import claude_agent_sdk as sdk

        events = []
        messages = []

        async def emit(kind, message, **kwargs):
            events.append((kind, kwargs))
            messages.append(message)

        async def claude_response():
            yield sdk.ResultMessage("success", 0, 0, False, 1, "claude-session")

        client = Mock(connect=AsyncMock(), query=AsyncMock(),
                      receive_response=claude_response)
        claude = ClaudeBackend()
        with patch.object(sdk, "ClaudeSDKClient", return_value=client) as factory:
            await claude.run("build", "/workspace", "claude-session", emit)
        options = factory.call_args.kwargs["options"]
        self.assertEqual(options.permission_mode, "auto")
        self.assertTrue(options.include_partial_messages)
        self.assertEqual(options.max_buffer_size, 64 * 1024 * 1024)
        self.assertEqual(options.resume, "claude-session")
        # Native ask rules can still reach the host and receive a denial.
        pending = asyncio.create_task(options.can_use_tool("Bash", {"command": "x"}, None))
        await asyncio.sleep(0)
        await claude.respond(events[-1][1]["request"]["id"], {"decision": "deny"})
        self.assertIsInstance(await pending, sdk.PermissionResultDeny)

        for session_id in [None, "codex-session"]:
            codex = CodexBackend()
            codex.io.start = AsyncMock()
            codex.io.send = AsyncMock()
            codex.io.read = AsyncMock(side_effect=[
                {"id": "q2", "method": "item/tool/requestUserInput", "params": {}},
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
            ])
            codex._call = AsyncMock(side_effect=[{}, {"thread": {"id": "codex-session"}}])
            await codex.run("build", "/workspace", session_id, emit)
            method, params = codex._call.call_args.args
            self.assertEqual(method, "thread/resume" if session_id else "thread/start")
            self.assertEqual(params["approvalPolicy"], "on-request")
            self.assertEqual(params["approvalsReviewer"], "auto_review")
            self.assertEqual(params["sandbox"], "workspace-write")
            self.assertEqual(events[-1][1]["request"]["method"], "item/tool/requestUserInput")

        opencode = OpenCodeBackend()
        opencode.session_id = "opencode-session"
        opencode._request = AsyncMock()
        events.clear()

        async def lines():
            for kind, props in [
                ("session.status", {"status": {"type": "busy"}}),
                ("permission.asked", {"id": "p1", "permission": "bash"}),
                ("question.asked", {"id": "q1", "questions": [{"question": "Which port?"}]}),
                ("session.status", {"status": {"type": "idle"}}),
            ]:
                yield "data: " + json.dumps({"type": kind, "properties": {
                    "sessionID": opencode.session_id, **props}})

        @asynccontextmanager
        async def stream(*args, **kwargs):
            yield Mock(raise_for_status=Mock(), aiter_lines=lines)

        opencode.http = Mock(stream=stream)
        await opencode.run("build", "/workspace", opencode.session_id, emit)
        opencode._request.assert_any_await("POST", "/permission/p1/reply", json={"reply": "once"})
        waiting = [data["request"] for kind, data in events if kind == "job_waiting"]
        self.assertEqual([(r["id"], r["method"]) for r in waiting], [("q1", "question")])
        self.assertIn("Which port?", messages)
        # Native idle can arrive before HTTP acknowledges the answer.
        opencode._request.side_effect = lambda *a, **kw: opencode._requests.clear()
        await opencode.respond("q1", {"answers": [["blue"]]})
        opencode._request.assert_awaited_with("POST", "/question/q1/reply",
                                            json={"answers": [["blue"]]})

        for session_id in [None, "hermes-session"]:
            events.clear()
            hermes = HermesBackend()
            hermes.io.start = AsyncMock()
            hermes.io.send = AsyncMock()
            hermes.io.read = AsyncMock(side_effect=[
                {"method": "session/update", "params": {"update": {
                    "sessionUpdate": "agent_message_chunk", "messageId": "m1",
                    "content": {"type": "text", "text": "Built site"}}}},
                {"id": "p2", "method": "session/request_permission", "params": {
                    "toolCall": {"toolCallId": "perm-1", "title": "Run rm", "kind": "execute",
                                 "rawInput": {"command": "rm -rf build"}},
                    "options": [{"optionId": "allow_once", "kind": "allow_once"},
                                {"optionId": "deny", "kind": "reject_once"}]}},
                {"id": "q3", "method": "elicitation/create", "params": {"message": "Which port?"}},
                {"id": "q4", "method": "elicitation/create", "params": {
                    "message": "Which features?",
                    "requestedSchema": {"type": "object", "properties": {
                        "answer": {"type": "array", "items": {"type": "string", "enum": ["auth", "tls"]}}}}}},
                {"id": "q5", "method": "session/request_permission", "params": {
                    "toolCall": {"toolCallId": "clarify-1", "title": "Which port?", "kind": "other",
                                 "rawInput": {"question": "Which port?", "choices": ["8080", "3000"]}},
                    "options": [{"optionId": "choice-0", "kind": "allow_once", "name": "8080"},
                                {"optionId": "choice-1", "kind": "allow_once", "name": "3000"},
                                {"optionId": "skip", "kind": "reject_once", "name": "Skip"}]}},
                {"id": 1, "result": {"stopReason": "end_turn"}},
            ])
            hermes._call = AsyncMock(side_effect=[{}, {"sessionId": "hermes-session"}, {}])
            result = await hermes.run("build", "/workspace", session_id, emit)
            self.assertEqual(result["state"], "completed")
            self.assertEqual(result["message"], "Built site")
            calls = hermes._call.call_args_list
            self.assertEqual(calls[1].args[0], "session/resume" if session_id else "session/new")
            self.assertEqual(calls[2].args, ("session/set_mode", {
                "sessionId": "hermes-session", "modeId": "dont_ask"}))
            waiting = [data["request"] for kind, data in events if kind == "job_waiting"]
            self.assertEqual([(r["id"], r["method"]) for r in waiting],
                             [("p2", "permission"), ("q3", "question"), ("q4", "question"), ("q5", "question")])
            self.assertEqual(waiting[0]["input"], {"command": "rm -rf build"})

        hermes = HermesBackend()
        hermes.io.send = AsyncMock()
        hermes._requests = {
            "p2": {"id": 7, "method": "session/request_permission", "kind": "permission",
                   "options": [{"optionId": "allow_once", "kind": "allow_once"},
                               {"optionId": "deny", "kind": "reject_once"}]},
            "q3": {"id": 8, "method": "elicitation/create", "kind": "question", "multi": False},
            "q4": {"id": 9, "method": "elicitation/create", "kind": "question", "multi": True},
            "q5": {"id": 10, "method": "session/request_permission", "kind": "question",
                   "options": [{"optionId": "choice-0", "kind": "allow_once", "name": "8080"},
                               {"optionId": "choice-1", "kind": "allow_once", "name": "3000"},
                               {"optionId": "skip", "kind": "reject_once", "name": "Skip"}]},
            "q6": {"id": 11, "method": "session/request_permission", "kind": "question",
                   "options": [{"optionId": "choice-0", "kind": "allow_once", "name": "8080"},
                               {"optionId": "skip", "kind": "reject_once", "name": "Skip"}]},
        }
        await hermes.respond("p2", {"decision": "allow"})
        hermes.io.send.assert_any_await({"jsonrpc": "2.0", "id": 7, "result": {
            "outcome": {"outcome": "selected", "optionId": "allow_once"}}})
        await hermes.respond("q3", {"answers": [["8080"]]})
        hermes.io.send.assert_any_await({"jsonrpc": "2.0", "id": 8, "result": {
            "action": "accept", "content": {"answer": "8080"}}})
        await hermes.respond("q4", {"answers": [["auth", "tls"]]})
        hermes.io.send.assert_any_await({"jsonrpc": "2.0", "id": 9, "result": {
            "action": "accept", "content": {"answer": ["auth", "tls"]}}})
        await hermes.respond("q5", {"answer": "8080"})
        hermes.io.send.assert_any_await({"jsonrpc": "2.0", "id": 10, "result": {
            "outcome": {"outcome": "selected", "optionId": "choice-0"}}})
        await hermes.respond("q6", {"answer": "skip"})
        hermes.io.send.assert_any_await({"jsonrpc": "2.0", "id": 11, "result": {
            "outcome": {"outcome": "selected", "optionId": "skip"}}})

        hermes.io.process = object()
        hermes.session_id = "hermes-session"
        hermes.io.send.reset_mock()
        hermes._requests = {
            "p7": {"id": 12, "method": "session/request_permission", "kind": "permission", "options": []},
            "q8": {"id": 13, "method": "elicitation/create", "kind": "question", "multi": False},
        }
        await hermes.interrupt()
        self.assertEqual(hermes._requests, {})
        hermes.io.send.assert_any_await({"jsonrpc": "2.0", "id": 12, "result": {
            "outcome": {"outcome": "cancelled"}}})
        hermes.io.send.assert_any_await({"jsonrpc": "2.0", "id": 13, "result": {
            "action": "cancel"}})
        hermes.io.send.assert_any_await({"jsonrpc": "2.0", "method": "session/cancel",
                                         "params": {"sessionId": "hermes-session"}})

    async def test_discovery_and_missing_cli(self):
        # Passive lookup must neither run a CLI nor create a job for a missing one.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            binary = root / "codex"
            binary.write_text("unused executable")
            bundled = root / "_bundled" / "claude"
            bundled.parent.mkdir()
            bundled.write_text("unused SDK executable")
            with patch("voice_agent.jobs.discovery.shutil.which", return_value=None), \
                 patch("voice_agent.jobs.discovery._claude_candidates", return_value=[bundled]):
                self.assertEqual(installed_agents(), [])
                bundled.chmod(0o700)
                self.assertEqual(installed_agents(), ["claude"])
            binary.chmod(0o700)
            with patch.dict("os.environ", {"PATH": str(root)}), \
                 patch("voice_agent.jobs.discovery._claude_candidates", return_value=[]):
                self.assertEqual(installed_agents(), ["codex"])
                manager = JobManager(root / "jobs")
                self.addAsyncCleanup(manager.close)
                with self.assertRaisesRegex(ValueError, "claude is not installed"):
                    await manager.start_agent("claude", "build")
                self.assertEqual((await manager.get_status())["jobs"], [])
                self.assertTrue(manager.events.empty())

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
            with self.assertRaisesRegex(ValueError, "not a question"):
                await manager.answer_question(job["job_id"], [["yes"]])
            await manager.respond_to_request(job["job_id"], "r1", {"decision": "deny"})
            await wait_for(manager, "job_done")
            self.assertEqual([event["type"] for event in manager.pending_notifications()], ["job_done"])
            for prompt in ["question", "codex-question"]:
                question = await manager.start_agent("fake", prompt)
                await wait_for(manager, "job_waiting")
                await manager.answer_question(question["job_id"], [["8080"]])
                await wait_for(manager, "job_done")
                response = {"answers": [["8080"]]} if prompt == "question" else {
                    "answers": {"port": {"answers": ["8080"]}}}
                self.assertEqual(manager._runners[question["job_id"]].answers, [("q1", response)])
                self.assertEqual((await manager.get_status(question["job_id"]))["state"], "completed")
            bad = await manager.start_agent("fake", "fail")
            event = await wait_for(manager, "job_failed")
            self.assertEqual(event["job_id"], bad["job_id"])
            self.assertEqual((await manager.get_status(bad["job_id"]))["state"], "failed")


if __name__ == "__main__":
    unittest.main()
