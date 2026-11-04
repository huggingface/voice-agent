"""Two offline checks: an independent viewer and the four native public streams."""

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import TestClient, TestServer

from voice_agent.app import App
from voice_agent.jobs import JobManager
from voice_agent.jobs.backends import ClaudeBackend, CodexBackend, HermesBackend, OpenCodeBackend
from voice_agent.jobs.trace import MAX_TEXT, WINDOW, append_trace, read_trace


def test_console_is_read_only_and_does_not_consume_voice_events(tmp_path):
    async def run():
        class Agent:
            async def run(self, prompt, cwd, session_id, emit):
                self.emit = emit
                await emit("job_progress", "Editing the site")
                await emit("job_trace", '\x1b[31m<img src=x onerror=alert(1)>\x1b[0m',
                           stream="output", entry_id="build")
                ready.set()
                await done.wait()
                return {"state": "completed", "message": "Ready"}

            async def interrupt(self):
                done.set()

            async def close(self):
                pass

        ready, done = asyncio.Event(), asyncio.Event()
        agent = Agent()
        jobs = JobManager(tmp_path, backends={"fake": lambda: agent})
        app = App("ws://unused", None, jobs=jobs, agents=["fake"])
        client = TestClient(TestServer(app.face.app))
        await client.start_server()
        try:
            assert "error" in await app.tools.call("show_terminal", {})
            job = await jobs.start_agent("fake", "Build a site")
            jid = app.current_job = job["job_id"]
            await asyncio.wait_for(ready.wait(), 2)
            queue_size = jobs.events.qsize()
            before = await jobs.get_status(jid)
            append_trace(tmp_path, "other-job", "run", "another job's private text")
            url = app.face.console.url("", jid)
            page = await client.get(url)
            assert page.status == 200 and "no-store" in page.headers["Cache-Control"]
            assert "Follow output" in await page.text()
            assert (await client.get(f"/console/{jid}/data")).status == 401
            data_url = url.replace("?", "/data?")
            assert (await client.get(data_url + "&after=-1")).status == 400
            assert (await client.get(data_url.replace(jid, "missing"))).status == 404
            data = await (await client.get(data_url)).json()
            assert data["job"]["state"] == "running"
            text = json.dumps(data)
            assert '<img src=x onerror=alert(1)>' in text and "\\u001b" not in text
            assert "private text" not in text
            assert jobs.events.qsize() == queue_size and await jobs.get_status(jid) == before
            await agent.emit("job_trace", "\nBuild passed", stream="output", entry_id="build", append=True)
            update = await (await client.get(data_url + f'&after={data["cursor"]}')).json()
            assert len(update["entries"]) == 1 and update["entries"][0]["append"]
            assert update["entries"][0]["text"] == "\nBuild passed"
            with patch("voice_agent.app.webbrowser.open", return_value=True) as opened:
                result = await app.tools.call("show_terminal", {})
                assert result == {"opened": True, "job_id": jid, "read_only": True}
                assert opened.call_args.args[0] == app.face.console.url(app.face.url, jid)
                assert "key" not in json.dumps(result)
            await client.close()  # closing the browser connection must never cancel the job
            assert (await jobs.get_status(jid))["state"] == "running" and not done.is_set()
            done.set()
            await asyncio.wait_for(jobs._tasks[jid], 2)
            assert len(jobs.pending_notifications()) == 1
            assert (await jobs.console_data(jid, update["cursor"]))["job"]["state"] == "completed"
            assert len(jobs.pending_notifications()) == 1
            # Bounded records, a recent-tail open, and an unfinished journal write.
            append_trace(tmp_path, jid, "old", "x" * (MAX_TEXT + 1))
            assert "[truncated]" in json.dumps(read_trace(tmp_path, jid))
            for n in range(25):
                append_trace(tmp_path, "other-job", "run", "x" * MAX_TEXT)
            tail = read_trace(tmp_path, jid)
            assert tail["cursor"] > WINDOW and not tail["more"]
            path = tmp_path / "events.jsonl"
            cursor = path.stat().st_size
            with path.open("ab") as f:
                f.write(b'{"type":"job_done","job_id":"' + jid.encode() + b'","message":"later"')
            assert read_trace(tmp_path, jid, cursor)["cursor"] == cursor
            with path.open("ab") as f:
                f.write(b'}\n')
            assert read_trace(tmp_path, jid, cursor)["entries"][0]["text"] == "later"
        finally:
            done.set()
            await client.close()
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
            yield sdk.AssistantMessage([sdk.ThinkingBlock("private thought", "sig"), sdk.TextBlock("Public reply"),
                                        sdk.ToolUseBlock("t1", "Bash", {"command": "pwd"})], "fake")
            yield sdk.UserMessage([sdk.ToolResultBlock("t1", "tool output")])
            yield sdk.ResultMessage("success", 0, 0, False, 1, "session")

        claude = ClaudeBackend()
        with patch.object(sdk, "ClaudeSDKClient", return_value=Mock(
                connect=AsyncMock(), query=AsyncMock(), receive_response=response)):
            await claude.run("build", "/workspace", None, emit)
        assert any(text == "tool output" for text, _ in records)
        assert any(meta["stream"] == "tool" and "pwd" in text for text, meta in records)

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
            {"method": "session/update", "params": {"update": {"sessionUpdate": "tool_call", "toolCallId": "t", "title": "Terminal", "rawInput": {"command": "pwd"}}}},
            {"method": "session/update", "params": {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "t", "status": "completed", "content": [{"type": "content", "content": {"type": "text", "text": "tool output"}}]}}},
            {"id": 1, "result": {"stopReason": "end_turn"}},
        ])
        await hermes.run("build", "/workspace", "session", emit)
        assert records[-1][0] == "tool output"
        assert "private thought" not in json.dumps(records) and "user echo" not in json.dumps(records)

    asyncio.run(run())
