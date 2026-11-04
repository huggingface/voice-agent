"""Two offline checks: independent journal reads and the four native public streams."""

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock, patch

from voice_agent.jobs import JobManager
from voice_agent.jobs.backends import ClaudeBackend, CodexBackend, HermesBackend, OpenCodeBackend
from voice_agent.jobs.trace import MAX_TEXT, WINDOW, append_trace, read_trace


def test_activity_does_not_consume_voice_events(tmp_path):
    async def run():
        class Agent:
            async def run(self, prompt, cwd, session_id, emit):
                self.emit = emit
                await emit("job_trace", "<img src=x onerror=alert(1)>", stream="output", entry_id="build")
                await emit("job_progress", "Short voice summary")
                await emit("job_waiting", "Which port?", request={"id": "q1", "method": "question"})
                ready.set()
                await done.wait()
                await emit("job_trace", "Rea", stream="assistant", entry_id="final", append=True)
                await emit("job_trace", "dy", stream="assistant", entry_id="final", append=True)
                await emit("job_trace", "Ready", stream="assistant", entry_id="final")
                return {"state": "completed", "message": getattr(self, "result_message", "Ready")}

            async def interrupt(self):
                done.set()

            async def close(self):
                pass

        ready, done = asyncio.Event(), asyncio.Event()
        agent = Agent()
        jobs = JobManager(tmp_path, backends={"fake": lambda: agent})
        try:
            job = await jobs.start_agent("fake", "Build a site")
            jid = job["job_id"]
            await asyncio.wait_for(ready.wait(), 2)
            queue_size = jobs.events.qsize()
            before = await jobs.get_status(jid)
            append_trace(tmp_path, "other-job", "run", "another job's private text")
            data = await jobs.activity(jid)
            text = json.dumps(data)
            assert data["state"] == "waiting_for_user" and data["agent"] == "fake"
            assert "private text" not in text and "Short voice summary" not in text
            assert {line["kind"] for line in data["lines"]} >= {"you", "output", "ask", "status"}
            assert jobs.events.qsize() == queue_size and await jobs.get_status(jid) == before
            assert len(jobs.pending_notifications()) == 1
            await agent.emit("job_trace", "\x1b[31mBuild passed\x1b[0m", stream="output", entry_id="build", append=True)
            update = await jobs.activity(jid, data["next"])
            assert len(update["lines"]) == 1
            assert update["lines"][0]["append"] and update["lines"][0]["text"] == "Build passed"
            output = next(line for line in data["lines"] if line["kind"] == "output")
            assert update["lines"][0]["id"] == output["id"]
            assert (await jobs.activity(jid, update["next"]))["lines"] == []
            assert not done.is_set()  # stopping reads has no job-control side effect
            done.set()
            await asyncio.wait_for(jobs._tasks[jid], 2)
            final = await jobs.activity(jid, update["next"])
            assert final["state"] == "completed"
            statuses = [line["text"] for line in final["lines"] if line["kind"] == "status"]
            assert statuses == ["Turn completed"]
            assert len(jobs.pending_notifications()) == 1
            assert jobs.pending_notifications()[0]["message"] == "Ready"  # spoken summary unchanged
            # Preserve a distinct result rather than hiding meaningful new information.
            agent.result_message = "Different outcome"
            other = await jobs.start_agent("fake", "Another task")
            await asyncio.wait_for(jobs._tasks[other["job_id"]], 2)
            other_data = await jobs.activity(other["job_id"])
            assert "Different outcome" in [line["text"] for line in other_data["lines"] if line["kind"] == "status"]
            for jid_bad, cursor in [("missing", None), (jid, -1)]:
                try:
                    await jobs.activity(jid_bad, cursor)
                except ValueError:
                    pass
                else:
                    raise AssertionError("invalid job/cursor accepted")
            # Bounded records, a recent-tail open, and an unfinished journal write.
            append_trace(tmp_path, jid, "old", "x" * (MAX_TEXT + 1))
            assert "[truncated]" in json.dumps(read_trace(tmp_path, jid))
            for n in range(25):
                append_trace(tmp_path, "other-job", "run", "x" * MAX_TEXT)
            tail = read_trace(tmp_path, jid)
            assert tail["next"] > WINDOW and not tail["more"]
            path = tmp_path / "events.jsonl"
            cursor = path.stat().st_size
            with path.open("ab") as f:
                f.write(b'{"type":"job_done","job_id":"' + jid.encode() + b'","message":"later"')
            assert read_trace(tmp_path, jid, cursor)["next"] == cursor
            with path.open("ab") as f:
                f.write(b'}\n')
            assert read_trace(tmp_path, jid, cursor)["lines"][0]["text"] == "later"
            restored = JobManager(tmp_path, backends={})
            assert (await restored.activity(jid))["state"] == "completed"
            await restored.close()
        finally:
            done.set()
            await jobs.close()

    asyncio.run(run())


def test_native_public_text_and_tool_output():
    async def run():
        import claude_agent_sdk as sdk
        records = []

        async def emit(kind, message, **kwargs):
            if kind == "job_trace":
                records.append((message, kwargs))

        async def response():
            for event in [
                {"type": "message_start", "message": {"id": "m"}},
                {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "private thought"}},
                {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Public "}},
                {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "reply"}},
                {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}},
                {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"command":"pwd"}'}},
            ]:
                yield sdk.StreamEvent("event", "session", event)
            # Complete messages can contain one block, whose list index differs from the API index.
            yield sdk.AssistantMessage([sdk.TextBlock("Public reply")], "fake", message_id="m")
            yield sdk.AssistantMessage([sdk.ToolUseBlock("t1", "Bash", {"command": "pwd"})], "fake", message_id="m")
            yield sdk.UserMessage([sdk.ToolResultBlock("t1", "tool output")])
            yield sdk.ResultMessage("success", 0, 0, False, 1, "session")

        claude = ClaudeBackend()
        with patch.object(sdk, "ClaudeSDKClient", return_value=Mock(
                connect=AsyncMock(), query=AsyncMock(), receive_response=response)):
            await claude.run("build", "/workspace", None, emit)
        assert any(text == "tool output" for text, _ in records)
        assert any(meta["stream"] == "tool" and "pwd" in text for text, meta in records)

        text_rows = [meta["entry_id"] for text, meta in records if meta["stream"] == "assistant"]
        assert len(text_rows) == 4 and len(set(text_rows)) == 1  # empty + two chunks + snapshot
        assert any(meta.get("append") and text == '{"command":"pwd"}' for text, meta in records)

        codex = CodexBackend()
        codex.io.process, codex.thread = object(), "session"
        codex.io.send = AsyncMock()
        codex.io.read = AsyncMock(side_effect=[
            {"method": "item/reasoning/summaryTextDelta", "params": {"delta": "private thought"}},
            {"method": "item/agentMessage/delta", "params": {"itemId": "a", "delta": "Public reply"}},
            {"method": "item/commandExecution/outputDelta", "params": {"itemId": "c", "delta": "tool output"}},
            {"method": "item/completed", "params": {"item": {"id": "c", "type": "commandExecution", "command": "pwd", "aggregatedOutput": "tool output"}}},
            {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
        ])
        await codex.run("build", "/workspace", "session", emit)
        assert any(meta.get("append") and text == "tool output" for text, meta in records)

        opencode = OpenCodeBackend()
        opencode.session_id, opencode._request = "session", AsyncMock()

        async def lines():
            for kind, props in [
                ("session.status", {"status": {"type": "busy"}}),
                ("message.updated", {"info": {"id": "user", "role": "user"}}),
                ("message.part.updated", {"part": {"id": "u", "messageID": "user", "type": "text", "text": "user echo"}}),
                ("message.updated", {"info": {"id": "agent", "role": "assistant"}}),
                ("message.part.updated", {"part": {"id": "r", "messageID": "agent", "type": "reasoning", "text": "private thought"}}),
                ("message.part.delta", {"partID": "r", "field": "text", "delta": "private thought"}),
                ("message.part.updated", {"part": {"id": "a", "messageID": "agent", "type": "text", "text": "Public reply"}}),
                ("message.part.delta", {"partID": "a", "field": "text", "delta": " continued"}),
                ("message.part.updated", {"part": {"id": "t", "type": "tool", "tool": "bash", "state": {"input": {"command": "pwd"}, "status": "completed", "output": "tool output"}}}),
                ("session.status", {"status": {"type": "idle"}}),
            ]:
                yield "data: " + json.dumps({"type": kind, "properties": {"sessionID": "session", **props}})

        @asynccontextmanager
        async def stream(*args, **kwargs):
            yield Mock(raise_for_status=Mock(), aiter_lines=lines)
        opencode.http = Mock(stream=stream)
        result = await opencode.run("build", "/workspace", "session", emit)
        assert result["message"] == "Public reply continued"

        hermes = HermesBackend()
        hermes.io.process, hermes.session_id = object(), "session"
        hermes.io.send = AsyncMock()
        hermes.io.read = AsyncMock(side_effect=[
            {"method": "session/update", "params": {"update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "private thought"}}}},
            {"method": "session/update", "params": {"update": {"sessionUpdate": "agent_message_chunk", "messageId": "m", "content": {"type": "text", "text": "Public reply"}}}},
            {"method": "session/update", "params": {"update": {"sessionUpdate": "tool_call", "toolCallId": "t", "title": "Terminal", "rawInput": None, "content": [{"type": "content", "content": {"type": "text", "text": "pwd"}}]}}},
            {"method": "session/update", "params": {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "t", "status": "completed", "content": [{"type": "content", "content": {"type": "text", "text": "tool output"}}]}}},
            {"id": 1, "result": {"stopReason": "end_turn"}},
        ])
        await hermes.run("build", "/workspace", "session", emit)
        assert records[-1][0] == "tool output"
        assert records[-2][1]["stream"] == "tool" and records[-2][0] == "pwd"
        assert "private thought" not in json.dumps(records) and "user echo" not in json.dumps(records)

    asyncio.run(run())
