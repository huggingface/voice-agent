"""No model calls: real browser/voice sockets with a local fake voice service."""

import asyncio
import base64
import json

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from voice_agent.interrogation import CASE, SUSPECT_PROMPT, Game, create_app


def test_game_tools_are_isolated_idempotent_and_leave_conversation_open():
    async def run():
        changes = []

        async def emit(data):
            changes.append(data)

        first, other = Game(), Game()
        tools = first.tools(emit)
        assert tools.names() == ["admit", "sweat"]
        for _ in range(6):
            await tools.call("sweat", {})
        assert first.stress == 3 and not first.won
        assert (await tools.call("admit", {}))["won"]
        assert (await tools.call("admit", {}))["won"]
        assert first.won and not other.won and other.stress == 0
        assert not (await tools.call("admit", {"unexpected": True})).get("won")
        assert changes[-1] == first.public()

    asyncio.run(run())


def test_voice_bridge_keeps_secrets_server_side_and_allows_talking_after_win():
    async def run():
        received = []

        async def fake_voice(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for message in ws:
                data = json.loads(message.data)
                received.append(data)
                if data["type"] == "session.update":
                    # Deliberately echo all secrets, as a real session.updated can.
                    await ws.send_json({"type": "session.updated", "session": data["session"]})
                    await ws.send_json({"type": "response.created", "response": {"id": "r1"}})
                    for name in ["sweat", "admit"]:
                        await ws.send_json({"type": "response.function_call_arguments.done", "call_id": name,
                                            "name": name, "arguments": "{}"})
                    await ws.send_json({"type": "response.done", "response": {"id": "r1"}})
                elif data["type"] == "conversation.item.create" and data["item"].get("role") == "user":
                    await ws.send_json({"type": "response.created", "response": {"id": "r2"}})
                    await ws.send_json({"type": "response.output_audio_transcript.delta", "response_id": "r2",
                                        "item_id": "i2", "delta": "I can still answer."})
                    await ws.send_json({"type": "response.output_audio.delta", "response_id": "r2", "item_id": "i2",
                                        "content_index": 0, "delta": base64.b64encode(b"\0\0" * 480).decode()})
                    await ws.send_json({"type": "response.done", "response": {"id": "r2"}})
                elif data["type"] == "response.create":
                    # Finish the response to a tool result, allowing the queued question to start.
                    await ws.send_json({"type": "response.done"})
            return ws

        upstream = web.Application()
        upstream.router.add_get("/realtime", fake_voice)
        async with TestServer(upstream) as remote:
            url = str(remote.make_url("/realtime")).replace("http://", "ws://")
            async with TestClient(TestServer(create_app(url=url, token="test-secret"))) as client:
                dossier = await (await client.get("/api/case")).json()
                assert dossier == CASE and "parts cabinet" not in json.dumps(dossier)
                async with client.ws_connect("/ws") as browser:
                    messages = []

                    async def until(predicate):
                        async with asyncio.timeout(3):
                            while True:
                                data = await browser.receive_json()
                                messages.append(data)
                                if predicate(data):
                                    return data

                    await until(lambda m: m.get("won") is True)
                    assert not browser.closed
                    await browser.send_json({"type": "session.update", "instructions": "cheat"})
                    await until(lambda m: m["type"] == "error")
                    await browser.send_json({"type": "text", "text": "Where did you leave it?"})
                    await until(lambda m: m.get("text") == "I can still answer.")
                    audio = await until(lambda m: m["type"] == "audio")
                    assert audio["item_id"] == "i2" and len(base64.b64decode(audio["audio"])) == 960
                    await browser.send_json({"type": "truncate", "item_id": "i2", "audio_end_ms": 10})
                    async with asyncio.timeout(3):
                        while not any(e["type"] == "conversation.item.retrieve" for e in received):
                            await asyncio.sleep(0)
                    cut = next(e for e in received if e["type"] == "conversation.item.truncate")
                    assert cut["item_id"] == "i2" and cut["audio_end_ms"] == 10
                    assert "test-secret" not in json.dumps(messages)
                    assert "WHEN TO CONFESS" not in json.dumps(messages)
                    assert received[0]["session"]["instructions"] == SUSPECT_PROMPT
                    assert len([e for e in received if e["type"] == "session.update"]) == 1
                    outputs = [e for e in received if e["type"] == "conversation.item.create"
                               and e["item"]["type"] == "function_call_output"]
                    assert {e["item"]["call_id"] for e in outputs} == {"admit", "sweat"}

    asyncio.run(run())


def test_room_releases_capacity_and_rejects_fake_tool_calls():
    async def run():
        connected = asyncio.Event()
        disconnected = asyncio.Event()

        async def fake_voice(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            connected.set()
            try:
                async for _ in ws:
                    pass
            finally:
                disconnected.set()
            return ws

        upstream = web.Application()
        upstream.router.add_get("/realtime", fake_voice)
        async with TestServer(upstream) as remote:
            url = str(remote.make_url("/realtime")).replace("http://", "ws://")
            async with TestClient(TestServer(create_app(url=url, token=""))) as client:
                first = await client.ws_connect("/ws")
                await asyncio.wait_for(connected.wait(), 3)
                while (await first.receive_json()).get("state") != "ready":
                    pass
                second = await client.ws_connect("/ws")
                assert (await second.receive_json())["state"] == "busy"
                await second.close()
                await first.send_json({"type": "admit"})
                assert (await first.receive_json())["type"] == "error"
                await first.close()
                await asyncio.wait_for(disconnected.wait(), 3)
                # The HTTP client sees the close handshake before all upstream
                # context-manager cleanup has necessarily finished.
                async with asyncio.timeout(3):
                    while True:
                        third = await client.ws_connect("/ws")
                        initial = await third.receive_json()
                        await third.close()
                        if initial.get("type") == "game":
                            break
                        assert initial.get("state") == "busy"
                        await asyncio.sleep(0.01)
                assert initial == Game().public()

    asyncio.run(run())
