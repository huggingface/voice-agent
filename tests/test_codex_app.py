"""Desktop IPC regression checks; no app, microphone or model required."""

import asyncio
import json
import struct
from unittest.mock import AsyncMock, Mock, patch

from voice_agent.app import App
from voice_agent.jobs import JobManager
from voice_agent.jobs.codex_app import CodexAppBackend, DesktopConnection, apply_patches, turns


def test_desktop_frames_route_only_owned_chat():
    async def run():
        async def peer(reader, writer):
            async def receive():
                size, = struct.unpack("<I", await reader.readexactly(4))
                return json.loads(await reader.readexactly(size))

            async def send(value):
                payload = json.dumps(value).encode()
                frame = struct.pack("<I", len(payload)) + payload
                # The receiver must handle split headers and payloads.
                for part in (frame[:2], frame[2:7], frame[7:]):
                    writer.write(part)
                    await writer.drain()
                    await asyncio.sleep(0)

            try:
                while True:
                    request = await receive()
                    method = request["method"]
                    if method == "thread-stream-following-changed":
                        if not request["params"]["following"]:
                            return
                        for thread, owner, target in (("other", "owner", "voice"), ("chat", "impostor", "voice"),
                                                       ("chat", "owner", "other"), ("chat", "owner", "voice")):
                            await send({"type": "broadcast", "method": "thread-stream-state-changed", "version": 11,
                                        "sourceClientId": owner, "targetClientIds": [target],
                                        "params": {"hostId": "local", "conversationId": thread,
                                                   "change": {"type": "snapshot", "revision": 1,
                                                              "conversationState": {"id": thread}}}})
                    else:
                        result = {"clientId": "voice"} if method == "initialize" else {}
                        await send({"type": "response", "requestId": request["requestId"], "resultType": "success",
                                    "handledByClientId": "owner", "result": result})
            except asyncio.IncompleteReadError:
                pass
            finally:
                writer.close()
                await writer.wait_closed()

        # macOS Unix sockets have short path limits; pytest paths can exceed them.
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory(prefix="va-ipc-") as directory:
            socket = str(Path(directory) / "ipc.sock")
            server = await asyncio.start_unix_server(peer, socket)
            connection = DesktopConnection("chat", socket)
            try:
                await connection.connect()
                await connection.request("thread-owner-discovery", {"hostId": "local", "conversationId": "chat"})
                await connection.follow()
                event = await asyncio.wait_for(connection.changes.get(), 1)
                assert event["conversationState"] == {"id": "chat"}
                assert connection.changes.empty()
            finally:
                await connection.close()
                server.close()
                await server.wait_closed()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_canonical_history_and_array_patches():
    state = {"turnHistory": {"history": {"entitiesByKey": {"a": {"turnId": "first"}, "b": {"turnId": "last"}},
                                          "islands": [{"entries": [{"value": "b"}, {"value": "a"}]}]}},
             "turns": [], "items": [{"text": "old"}, {"text": "remove"}]}
    assert [t["turnId"] for t in turns(state)] == ["last", "first"]
    patch_value = {"text": "new"}
    apply_patches(state, [{"op": "add", "path": ["items", 1], "value": patch_value},
                          {"op": "remove", "path": ["items", 2]},
                          {"op": "replace", "path": ["items", 0, "text"], "value": "updated"}])
    assert state["items"] == [{"text": "updated"}, {"text": "new"}]
    state["items"][1]["text"] = "changed locally"
    assert patch_value == {"text": "new"}


def test_desktop_turn_waits_for_its_own_completion():
    async def run():
        backend = CodexAppBackend()
        backend.connection = Mock(close=AsyncMock())
        backend.thread = "chat"
        backend.state = {"turns": []}
        seen = []

        async def control(method, **params):
            request = params["turnStart"]["request"]
            assert request["threadId"] == "chat"
            own = {"turnId": "own", "params": {"clientUserMessageId": request["clientUserMessageId"]},
                   "status": "inProgress", "items": [{"id": "private", "type": "reasoning", "text": "secret"}]}
            backend.state = {"turns": [{"turnId": "other", "status": "completed", "items": []}, own]}
            return {"result": {"turn": {"id": "own"}}}

        async def update():
            own = backend.state["turns"][-1]
            own["status"] = "completed"
            own["items"].append({"id": "reply", "type": "agentMessage", "text": "Done"})

        async def emit(kind, message="", **extra):
            seen.append((kind, message, extra))

        backend._control, backend._update = control, update
        result = await backend.run("Task", "/workspace", None, emit)
        assert result == {"session_id": "chat", "state": "completed", "message": "Done"}
        assert any(kind == "job_input" for kind, _, _ in seen)
        assert all("secret" not in message for _, message, _ in seen)
        assert backend.turn is None and not backend._running

    asyncio.run(run())


def test_bootstrap_persists_empty_chat_without_inference():
    async def run():
        bootstrap = Mock(io=Mock(start=AsyncMock(), send=AsyncMock()), close=AsyncMock())
        bootstrap._call = AsyncMock(side_effect=[{}, {"thread": {"id": "chat"}}, {}])
        with patch("voice_agent.jobs.codex_app.CodexBackend", return_value=bootstrap), \
             patch("voice_agent.jobs.codex_app.codex_executable", return_value="codex"):
            assert await CodexAppBackend()._new_thread("/workspace", "Build a demo") == "chat"
        assert [call.args[0] for call in bootstrap._call.call_args_list] == ["initialize", "thread/start", "thread/name/set"]
        bootstrap.close.assert_awaited_once()

    asyncio.run(run())


def test_permissions_and_questions_keep_native_request_ids():
    async def run():
        backend = CodexAppBackend()
        backend._control = AsyncMock()
        backend._requests = {"17": {"id": 17, "method": "item/commandExecution/requestApproval"},
                             "q": {"id": "q", "method": "item/tool/requestUserInput"}}
        await backend.respond("17", {"decision": "decline"})
        backend._control.assert_awaited_with("thread-follower-command-approval-decision", requestId=17, decision="decline")
        response = {"answers": {"port": {"answers": ["8080"]}}}
        await backend.respond("q", response)
        backend._control.assert_awaited_with("thread-follower-submit-user-input", requestId="q", response=response)
        backend._control.reset_mock()
        backend.connection = Mock(close=AsyncMock())
        await backend.close()
        backend._control.assert_not_awaited()  # Disconnecting cannot interrupt other app work.

    asyncio.run(run())


def test_approval_answered_in_app_clears_voice_notification(tmp_path):
    async def run():
        gate = asyncio.Event()

        class Agent:
            async def run(self, prompt, cwd, session_id, emit):
                await emit("job_waiting", "Allow?", request={"id": "17", "method": "permission"})
                await gate.wait()
                await emit("job_requests_resolved", "Answered in Codex", request_ids=["17"])
                await asyncio.Event().wait()

            async def interrupt(self):
                pass

            async def close(self):
                pass

        jobs = JobManager(tmp_path, backends={"fake": Agent})
        try:
            jid = (await jobs.start_agent("fake", "Task"))["job_id"]
            while (await jobs.events.get())["type"] != "job_waiting":
                pass
            gate.set()
            while (await jobs.events.get())["message"] != "Answered in Codex":
                pass
            assert (await jobs.get_status(jid))["state"] == "running"
            assert (await jobs.get_status(jid))["request"] is None
            assert not jobs.pending_notifications()
        finally:
            # Avoid a deliberately unresponsive fake consuming the stop timeout.
            for task in list(jobs._tasks.values()):
                task.cancel()
            await jobs.close()

    asyncio.run(asyncio.wait_for(run(), 2))


def test_app_mode_selects_desktop_backend_and_codex_default():
    async def run():
        jobs = Mock()
        with patch("voice_agent.jobs.JobManager", return_value=jobs) as factory:
            app = App("ws://unused", None, agents=["codex"], codex_app=True)
        assert app.jobs is jobs
        assert factory.call_args.kwargs["backends"]["codex"] is CodexAppBackend
        assert factory.call_args.args[0].endswith("/codex-app")
        assert "Use Codex unless" in app.session.instructions
        assert "Use Claude Code unless" not in app.session.instructions

    asyncio.run(run())


def test_desktop_resolution_can_arrive_before_approval_reply(tmp_path):
    async def run():
        class Agent:
            async def run(self, prompt, cwd, session_id, emit):
                self.emit = emit
                await emit("job_waiting", "Allow?", request={"id": "17", "method": "permission"})
                await asyncio.Event().wait()

            async def respond(self, request_id, response):
                await self.emit("job_requests_resolved", "Answered in Codex", request_ids=[request_id])

            async def interrupt(self):
                pass

            async def close(self):
                pass

        jobs = JobManager(tmp_path, backends={"fake": Agent})
        try:
            jid = (await jobs.start_agent("fake", "Task"))["job_id"]
            while (await jobs.events.get())["type"] != "job_waiting":
                pass
            assert (await jobs.respond_to_request(jid, "17", {"decision": "deny"}))["accepted"]
            assert (await jobs.get_status(jid))["request"] is None
            assert not jobs.pending_notifications()
        finally:
            for task in list(jobs._tasks.values()):
                task.cancel()
            await jobs.close()

    asyncio.run(asyncio.wait_for(run(), 2))
