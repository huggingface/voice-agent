"""Exercise live team routing against an in-process realtime server and PCM source."""

import asyncio
import base64
import re
from unittest.mock import Mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from voice_agent import team_voice
from voice_agent.team import MODELS, Team, create_app


def test_voice_socket_lifecycle(tmp_path, monkeypatch):
    async def scenario():
        connections = asyncio.Queue()
        released = asyncio.Event()
        output = asyncio.Queue()

        class Audio:
            def __init__(self, rate, mic):
                assert rate == 24000
                self.mic = mic

            async def run(self):
                try:
                    await asyncio.Future()
                finally:
                    released.set()

            def play(self, pcm, *args):
                output.put_nowait(pcm)

            def clear(self):
                return []

        monkeypatch.setattr(team_voice, "Audio", Audio)

        async def realtime(request):
            assert "Authorization" not in request.headers
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            update = await ws.receive_json()
            incoming = asyncio.Queue()
            await connections.put((ws, update["session"], incoming))
            async for msg in ws:
                await incoming.put(msg.json())
            return ws

        app = web.Application()
        app.router.add_get("/v1/realtime", realtime)
        team = Team(tmp_path)
        async with TestServer(app) as backend:
            url = str(backend.make_url("/v1/realtime").with_scheme("ws"))
            async with TestClient(
                TestServer(create_app(team, 8787, url, ["one", "two"]))
            ) as client:
                headers = {"Host": "127.0.0.1:8787"}
                html = await (await client.get("/", headers=headers)).text()
                token = re.search('name="team" content="([^"]+)"', html)[1]
                denied = await client.ws_connect("/voice", headers=headers)
                await denied.send_json(dict(name="Ari", token="invalid"))
                await denied.receive()
                assert denied.closed and not team.voice
                control = await client.ws_connect("/voice", headers=headers)
                await control.send_json(dict(name="Ari", token=token))
                ws, session, incoming = await connections.get()
                assert session["audio"]["output"]["voice"] == "one"
                assert session["audio"]["input"]["turn_detection"]["interrupt_response"]
                for turn in ("first", "second"):
                    await team.voice.audio.mic(b"mic")
                    frame = await incoming.get()
                    assert base64.b64decode(frame["audio"]) == b"mic"
                    await ws.send_json(
                        dict(
                            type="conversation.item.input_audio_transcription.completed",
                            transcript=turn,
                        )
                    )
                    await ws.send_json(
                        dict(type="response.created", response={"id": turn})
                    )
                    await ws.send_json(
                        dict(
                            type="response.output_audio_transcript.delta",
                            delta="hello",
                            item_id=turn,
                        )
                    )
                    await ws.send_json(
                        dict(
                            type="response.output_audio.delta",
                            delta="YWJj",
                            item_id=turn,
                        )
                    )
                    await ws.send_json(
                        dict(type="response.done", response={"id": turn})
                    )
                    assert await output.get() == b"abc"
                assert [m["text"] for m in team.members["Ari"].history] == [
                    "first",
                    "hello",
                    "second",
                    "hello",
                ]
                # A closed transport should reconnect to the same agent, with
                # the original microphone and the conversation intact.
                await ws.close()
                _, resumed, _ = await connections.get()
                assert "second" in resumed["instructions"]
                assert not released.is_set()
                old = team.voice.session
                await old.tools.call(
                    "configure_team",
                    {
                        "agents": [
                            dict(
                                name="Mina",
                                parent="Ari",
                                role="Tester",
                                personality="Cheerful detective",
                            )
                        ]
                    },
                )
                await old.tools.call("switch_agent", {"name": "Mina"})
                _, session, _ = await connections.get()
                assert "Cheerful detective" in session["instructions"]
                assert "hello" not in session["instructions"]
                assert session["audio"]["output"]["voice"] == "two"
                assert "error" in await old.tools.call("start_work", {"task": "stale"})
                old.on_audio(b"old", "id", 0)
                assert output.empty()
                await control.send_json({"select": "Ari"})
                _, session, _ = await connections.get()
                assert "second" in session["instructions"]
                await control.close()
                await released.wait()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_background_work_keeps_voice_available(tmp_path):
    async def scenario():
        gate = asyncio.Event()

        async def run(*_):
            await gate.wait()
            return '{"reply":"Done"}'

        team = Team(tmp_path, run)
        link = team.voice = team_voice.VoiceLink(team, "ws://local", MODELS, [])
        link.audio = Mock()
        link.select("Ari")
        session = link.connect(None)
        result = await session.tools.call("start_work", {"task": "Build"})
        assert result["started"] == "Ari"
        assert (await session.tools.call("team_status", {}))["team"][0]["busy"]
        session.on_event("heard", "How is it going?")
        gate.set()
        await asyncio.gather(*team.tasks)
        assert team.members["Ari"].history[-1]["text"] == "Done"
        assert team.members["Ari"].history[-2]["text"] == "How is it going?"

    asyncio.run(scenario())
