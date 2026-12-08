"""One smoke test against a fake realtime server: tool call round trip, then a background notification."""

import asyncio
import json

from aiohttp import web
import pytest

from voice_agent.realtime import RealtimeSession
from voice_agent.tools import Tools


def test_tool_call_and_notify():
    async def run():
        got = []  # events the client sent, by type

        async def fake_server(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for m in ws:
                ev = json.loads(m.data)
                got.append(ev)
                if ev["type"] == "session.update":  # model answers with a tool call
                    for out in ({"type": "response.created"},
                                {"type": "response.function_call_arguments.done", "call_id": "c1",
                                 "name": "display", "arguments": json.dumps({"text": "hi"})},
                                {"type": "response.done"}):
                        await ws.send_str(json.dumps(out))
                if ev["type"] == "response.create":
                    if [e["type"] for e in got].count("response.create") == 2:
                        await ws.close()
                    else:
                        await ws.send_str(json.dumps({"type": "response.created"}))
                        await ws.send_str(json.dumps({"type": "response.done"}))
            return ws

        app = web.Application()
        app.router.add_get("/v1/realtime", fake_server)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        tools = Tools()
        shown = []
        tools.add("display", "show", {"type": "object"}, lambda text: shown.append(text) or {"shown": True})
        session = RealtimeSession(f"ws://127.0.0.1:{port}/v1/realtime", None, tools, "be brief", on_audio=lambda *args: None)

        async def notify_after_tool():
            while not shown:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            await session.notify("claude job 1 finished")

        await asyncio.wait_for(asyncio.gather(session.run(), notify_after_tool()), 5)
        await runner.cleanup()
        return got, shown

    got, shown = asyncio.run(run())
    types = [e["type"] for e in got]
    assert shown == ["hi"]
    assert got[0]["session"]["tools"][0]["name"] == "display"
    output = next(e for e in got if e["type"] == "conversation.item.create")
    assert output["item"] == {"type": "function_call_output", "call_id": "c1", "output": '{"shown": true}'}
    note = [e for e in got if e["type"] == "conversation.item.create"][1]
    assert "claude job 1 finished" in note["item"]["content"][0]["text"]
    assert types.count("response.create") == 2


def test_parallel_lookups_finish_before_requesting_speech():
    async def run():
        gates = {name: asyncio.Event() for name in ("night", "today")}
        sent = []

        class Socket:
            closed = False

            async def send_str(self, data):
                sent.append(json.loads(data))

        async def lookup(period):
            await gates[period].wait()
            return {"period": period}

        tools = Tools()
        tools.add("briefing", "read work", {"type": "object"}, lookup)
        session = RealtimeSession("ws://unused", None, tools, "brief", lambda b: None)
        session.ws = Socket()
        await session.handle({"type": "response.created"})
        for call_id in gates:
            await session.handle({"type": "response.function_call_arguments.done", "call_id": call_id,
                                  "name": "briefing", "arguments": json.dumps({"period": call_id})})
        await session.handle({"type": "response.done"})
        await session.notify("A job finished")
        gates["night"].set()
        # Give the first tool enough time to send its output.
        while not sent:
            await asyncio.sleep(0)
        assert sent[0]["item"]["call_id"] == "night"
        assert not any(e["type"] == "response.create" for e in sent)
        gates["today"].set()
        await asyncio.gather(*list(session._tasks))
        assert [e["item"]["call_id"] for e in sent if e.get("item", {}).get("type") == "function_call_output"] == ["night", "today"]
        assert sent[-1]["type"] == "response.create"
        assert sum(e["type"] == "response.create" for e in sent) == 1
        assert not session._pending_tool_calls

    asyncio.run(asyncio.wait_for(run(), 2))


def test_tool_call_survives_a_closed_session_and_its_result_is_dropped():
    async def run():
        gate, started = asyncio.Event(), []

        class Socket:
            closed = False

            def __init__(self):
                self.sent = []

            async def send_str(self, data):
                self.sent.append(json.loads(data))

        async def start_agent(task):
            await gate.wait()
            started.append(task)  # the side effect: a job starts even if the session closed meanwhile
            return {"job_id": "1"}

        tools = Tools()
        tools.add("start_agent", "start", {"type": "object"}, start_agent)
        session = RealtimeSession("ws://unused", None, tools, "brief", lambda b: None)
        old = session.ws = Socket()
        await session.handle({"type": "response.function_call_arguments.done", "call_id": "c1",
                              "name": "start_agent", "arguments": json.dumps({"task": "build it"})})
        session.ws = new = Socket()  # Pause or a reconnect replaced the session while the tool ran
        gate.set()
        await asyncio.gather(*list(session._tasks))
        assert started == ["build it"]
        assert not any(e.get("item", {}).get("type") == "function_call_output" for e in old.sent + new.sent)
        assert session.tool_outputs_waiting == 0 and not session._pending_tool_calls

    asyncio.run(asyncio.wait_for(run(), 2))


@pytest.mark.parametrize("new_call_pending", [False, True])
def test_reconnect_during_output_send_keeps_new_session_state(new_call_pending):
    async def run():
        sending, finish_send, finish_new_call = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class Socket:
            closed = False

            def __init__(self, slow=False):
                self.slow, self.sent = slow, []

            async def send_str(self, data):
                self.sent.append(json.loads(data))
                if self.slow:
                    sending.set()
                    await finish_send.wait()

        async def lookup():
            await finish_new_call.wait()
            return {"period": "today"}

        tools = Tools()
        tools.add("display", "show", {}, lambda: {"shown": True})
        tools.add("lookup", "read work", {}, lookup)
        session = RealtimeSession("ws://unused", None, tools, "brief", lambda b: None)
        session.ws = Socket(slow=True)
        await session.handle({"type": "response.function_call_arguments.done", "call_id": "c1",
                              "name": "display", "arguments": "{}"})
        old_task = next(iter(session._tasks))
        await sending.wait()
        # run() gives the next session a fresh pending-call set. Reconnect
        # while its tool output is still waiting for the old socket to drain.
        session._pending_tool_calls = set()
        session.ws = new = Socket()
        if new_call_pending:
            # Call IDs belong to their own conversation; a new session may
            # reuse one while its tool is still running.
            await session.handle({"type": "response.function_call_arguments.done", "call_id": "c1",
                                  "name": "lookup", "arguments": "{}"})
        try:
            finish_send.set()
            await old_task
            assert new.sent == []
            assert session.tool_outputs_waiting == 0 and not session.responding
            assert session._pending_tool_calls == ({"c1"} if new_call_pending else set())
        finally:
            finish_new_call.set()
            await asyncio.gather(*list(session._tasks))
        if new_call_pending:
            assert new.sent[0]["item"]["output"] == '{"period": "today"}'
            assert new.sent[-1]["type"] == "response.create"

    asyncio.run(asyncio.wait_for(run(), 2))


def test_user_agent_sent_on_load_balancer_and_websocket(monkeypatch):
    async def run():
        seen = []

        async def session_post(request):
            seen.append(("session", request.headers.get("User-Agent")))
            return web.json_response({"state": "queued", "queue_id": "q1"})

        async def queue_get(request):
            seen.append(("queue", request.headers.get("User-Agent")))
            return web.json_response({"connect_url": f"ws://127.0.0.1:{port}/v1/realtime"})

        async def ws_handler(request):
            seen.append(("ws", request.headers.get("User-Agent")))
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.close()
            return ws

        app = web.Application()
        app.router.add_post("/session", session_post)
        app.router.add_get("/queue/q1", queue_get)
        app.router.add_get("/v1/realtime", ws_handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        async def no_sleep(_seconds):
            pass

        monkeypatch.setattr("voice_agent.realtime.asyncio.sleep", no_sleep)
        session = RealtimeSession(f"http://127.0.0.1:{port}", "tok", Tools(), "brief", on_audio=lambda *args: None)
        try:
            await asyncio.wait_for(session.run(), 5)
        finally:
            await runner.cleanup()
        return seen

    assert asyncio.run(run()) == [
        ("session", "hf-voice-agent"),
        ("queue", "hf-voice-agent"),
        ("ws", "hf-voice-agent"),
    ]
