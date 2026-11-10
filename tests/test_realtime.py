"""One smoke test against a fake realtime server: tool call round trip, then a background notification."""

import asyncio
import json

from aiohttp import web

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
