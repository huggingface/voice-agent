"""Exercise live team routing against an in-process realtime server and PCM source."""

import asyncio
import base64
import re
from unittest.mock import AsyncMock, Mock

import pytest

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
                # An open but unresponsive backend can be replaced explicitly.
                await control.send_json({"select": "Ari"})
                _, recovered, _ = await connections.get()
                assert "second" in recovered["instructions"]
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
                old.on_event("heard", "Let me talk to Mina.")
                _, session, _ = await connections.get()
                assert "Cheerful detective" in session["instructions"]
                assert "hello" not in session["instructions"]
                assert session["audio"]["output"]["voice"] == "two"
                assert "error" in await old.tools.call("start_work", {"task": "stale"})
                old.on_audio(b"old", "id", 0)
                assert output.empty()
                await control.send_json({"name": "Mina", "text": "Hey, put me Ari."})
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


def test_voice_delegation_stays_with_ari_and_pushes_reports(tmp_path, monkeypatch):
    async def scenario():
        requests = []
        finish = asyncio.Event()

        clock = Mock()
        clock.monotonic.side_effect = [0, 5, 16, 20]
        monkeypatch.setattr("voice_agent.team.time", clock)

        async def run(worker, workspace, prompt, progress):
            requests.append((worker.name, prompt))
            await progress("Early update")
            await progress("Checking reconnect behavior")
            await progress("Duplicate activity")
            await finish.wait()
            return '{"reply":"Missing reconnect test"}'

        team = Team(tmp_path, run)
        team.configure(
            [
                dict(name="Rev", role="Reviewer", parent="Ari"),
                dict(name="Min", role="Tester", parent="Rev"),
            ]
        )
        link = team.voice = team_voice.VoiceLink(team, "ws://local", MODELS, [])
        link.audio = Mock()
        link.select("Ari")
        session = link.connect(None)
        session.ws = Mock(closed=False)
        session.notify = AsyncMock()
        session.on_event(
            "heard", "Can you ask the reviewer to review PR number nine nine six?"
        )
        assert "switch_agent" not in session.tools.names()
        task = "Review PR 996 on huggingface/speech-to-speech"
        args = {"name": "the reviewer", "task": task}
        result = await session.tools.call("delegate_task", args)
        assert result["started"] == "Rev"
        assert "error" in await session.tools.call("delegate_task", args)
        await asyncio.sleep(0)
        assert len(requests) == 1 and requests[0][0] == "Rev" and task in requests[0][1]
        rev = team.members["Rev"]
        assert rev.history == [dict(sender="Ari", text=task)]
        assert link.selected == "Ari" and link.session is session
        session.notify.assert_awaited_once_with(
            "Work report: Rev: Checking reconnect behavior"
        )
        finish.set()
        await asyncio.gather(*team.tasks)
        session.notify.assert_awaited_with("Work report: Rev: Missing reconnect test")
        assert link.selected == "Ari" and link.session is session
        status = await session.tools.call("team_status", {})
        assert status["team"][1]["task"] == task
        assert status["team"][1]["update"] == "Missing reconnect test"
        assert not status["team"][1]["busy"]
        session.on_event("heard", "Talk to Rev about the review.")
        assert link.selected == "Ari"
        session.on_event("heard", "Talk to Rev.")
        assert link.selected == "Rev"
        assert task in link.connect(None).instructions

    asyncio.run(scenario())


def test_nested_reports_reach_ari_without_private_chat(tmp_path):
    async def scenario():
        team = Team(tmp_path, AsyncMock(side_effect=RuntimeError("Review failed")))
        team.configure(
            [
                dict(name="Rev", role="Reviewer", parent="Ari"),
                dict(name="Mina", role="Tester", parent="Rev"),
                dict(name="Joe", role="Tester", parent="Ari"),
            ]
        )
        ari, rev, mina, joe = team.members.values()
        with pytest.raises(ValueError):
            team.delegate(ari, "tester", "Ambiguous")
        with pytest.raises(ValueError):
            team.delegate(rev, "Joe", "Wrong branch")
        team.submit(mina, "Private question")
        await asyncio.gather(*team.tasks)
        assert not rev.history and not ari.history
        team.delegate(rev, "Mina", "Check edge cases")
        await asyncio.gather(*team.tasks)
        for manager in (ari, rev):
            assert manager.history[-1] == dict(
                sender="Mina", text="Error: Review failed"
            )
            assert "Private question" not in str(manager.history)
        assert not joe.history

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "request_text",
    [
        "hey, put me ari",
        "Hey Rev, could you please put me through to Ari?",
        "Put me back to the orchestrator, please.",
        "Switch me to Ari.",
        "Put Ari on, please!",
        "Can I speak to Ari?",
        "Connect me with Ari.",
    ],
)
def test_explicit_spoken_handoff(tmp_path, request_text):
    team = Team(tmp_path)
    team.configure([dict(name="Rev", role="Reviewer", parent="Ari")])
    link = team_voice.VoiceLink(team, "ws://local", MODELS, [])
    link.audio = Mock()
    link.select("Rev")
    session = link.connect(None)
    session.on_event("heard", request_text)
    assert link.selected == "Ari"
    assert link.connect(None).greeting
    assert not team.tasks


def test_named_assignment_and_ambiguous_role_do_not_switch(tmp_path):
    team = Team(tmp_path)
    team.configure(
        [dict(name=name, role="Reviewer", parent="Ari") for name in ("Rev", "Kai")]
    )
    link = team_voice.VoiceLink(team, "ws://local", MODELS, [])
    link.audio = Mock()
    link.select("Ari")
    session = link.connect(None)
    for utterance in (
        "Hey, ask Rev to review this.",
        "Tell Kai to talk to Rev.",
        "Don't put me through to Rev.",
        "Hey, put me through to the reviewer.",
    ):
        session.on_event("heard", utterance)
        assert link.selected == "Ari" and link.session is session
    session.on_event("heard", "Hey Ari, put me through to Rev.")
    assert link.selected == "Rev"
