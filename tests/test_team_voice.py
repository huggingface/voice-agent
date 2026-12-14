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
                # Selecting another speaker must not spend a session grant.
                await control.send_json({"speaker": "two"})
                change = await incoming.get()
                assert change["session"]["audio"]["output"]["voice"] == "two"
                assert connections.empty()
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
                await control.send_json({"name": "Ari", "text": "Let me talk to Mina."})
                mina_ws, session, _ = await connections.get()
                assert "Cheerful detective" in session["instructions"]
                assert "hello" not in session["instructions"]
                assert session["audio"]["output"]["voice"] == "two"
                assert "error" in await old.tools.call("start_work", {"task": "stale"})
                old.on_audio(b"old", "id", 0)
                assert output.empty()
                await mina_ws.send_json(
                    {
                        "type": "conversation.item.input_audio_transcription.completed",
                        "transcript": "Yeah, put me through to Ari.",
                    }
                )
                ari_ws, session, _ = await connections.get()
                assert "second" in session["instructions"]
                await ari_ws.send_json(
                    dict(
                        type="conversation.item.input_audio_transcription.completed",
                        transcript="Can you cut this conversation? I don't want you to listen to me anymore.",
                    )
                )
                await released.wait()
                async for _ in control:
                    pass
                assert control.closed and team.voice is None
                assert connections.empty()
                assert "Mina" in team.members
                # Only an explicit new connection can restart voice.
                released.clear()
                control = await client.ws_connect("/voice", headers=headers)
                await control.send_json(dict(name="Mina", token=token))
                await connections.get()
                await control.send_json({"name": "Mina", "text": "Stop listening."})
                await released.wait()
                async for _ in control:
                    pass
                assert control.closed and team.voice is None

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
        "Yeah, put me through to Ari.",
        "Okay, that's fine. I'm gonna ask the orchestrator. Can you connect me to him?",
        "I’d like to talk to Ari. Could you connect me with them?",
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
        "Yeah, don't put me through to Rev.",
        "Oh, but you said you were gonna put me through to Rev.",
        "Can you connect me to him?",
        "I'm gonna ask the reviewer. Can you connect me to her?",
        "I'm gonna ask Rev to fix it. Can you connect me to him?",
        "Hey, put me through to the reviewer.",
    ):
        session.on_event("heard", utterance)
        assert link.selected == "Ari" and link.session is session
    session.on_event("heard", "Hey Ari, put me through to Rev.")
    assert link.selected == "Rev"


@pytest.mark.parametrize(
    "stage", ["session", "queue", "handshake", "event", "json", "unavailable"]
)
def test_rate_limit_stops_voice_and_blocks_restart(tmp_path, monkeypatch, stage):
    async def scenario():
        hits = []
        released = asyncio.Event()

        class Audio:
            def __init__(self, *args):
                pass

            def clear(self):
                return []

            async def run(self):
                try:
                    await asyncio.Future()
                finally:
                    released.set()

        monkeypatch.setattr(team_voice, "Audio", Audio)

        async def endpoint(request):
            hits.append(request.path)
            if stage == "json":
                return web.json_response({"error": {"retry_after": 90}}, status=429)
            if stage == "unavailable":
                return web.Response(status=503, headers={"Retry-After": "90"})
            if request.path == "/session" and stage == "queue":
                return web.json_response({"state": "queued", "queue_id": "test"})
            if request.path == "/session" and stage in ("handshake", "event"):
                return web.json_response(
                    {
                        "connect_url": str(
                            backend.make_url("/realtime").with_scheme("ws")
                        )
                    }
                )
            if stage == "event":
                ws = web.WebSocketResponse()
                await ws.prepare(request)
                await ws.receive_json()
                await ws.send_json(
                    {"type": "error", "error": {"code": "rate_limit_exceeded"}}
                )
                await ws.close()
                return ws
            return web.Response(
                status=429, text="private body", headers={"Retry-After": "90"}
            )

        app = web.Application()
        app.router.add_route("*", "/{path:.*}", endpoint)
        team = Team(tmp_path)
        async with TestServer(app) as backend:
            async with TestClient(
                TestServer(create_app(team, 8787, str(backend.make_url("/"))))
            ) as client:
                headers = {"Host": "127.0.0.1:8787"}
                html = await (await client.get("/", headers=headers)).text()
                token = re.search('name="team" content="([^"]+)"', html)[1]
                for _ in range(2):
                    control = await client.ws_connect("/voice", headers=headers)
                    await control.send_json(dict(token=token, name="Ari"))
                    async for message in control:
                        if "error" in message.json():
                            error = message.json()["error"]
                            assert "Try again in" in error and "private" not in error
                            break
                    else:
                        pytest.fail("No rate-limit explanation")
                    await control.close()
                    await released.wait()
                assert hits.count("/session") == 1
                assert len(hits) == (
                    1 if stage in ("session", "json", "unavailable") else 2
                )
                assert team.voice_retry_at - team_voice.time.monotonic() > (
                    55 if stage == "event" else 85
                )

    asyncio.run(asyncio.wait_for(scenario(), 6))


def test_repeated_short_disconnects_are_bounded(tmp_path, monkeypatch):
    async def scenario():
        team = Team(tmp_path)
        link = team_voice.VoiceLink(team, "ws://local", MODELS, [])
        link.audio = Mock()
        link.select("Ari")
        run = AsyncMock(side_effect=[ConnectionError(), None, ConnectionError(), None])
        monkeypatch.setattr(team_voice.TeamSession, "run", run)
        assert team_voice.RETRY_DELAYS == (2, 8, 30)
        monkeypatch.setattr(team_voice, "RETRY_DELAYS", (0, 0, 0))
        with pytest.raises(team_voice.VoicePaused):
            await link.run()
        assert run.await_count == 4

    asyncio.run(asyncio.wait_for(scenario(), 2))


@pytest.mark.parametrize(
    "event, expected",
    [
        ({"type": "retry-after", "retry-after": 31}, 31),
        (
            {
                "type": "error",
                "error": {"message": "Too many requests. Retry-After: 47"},
            },
            47,
        ),
        (
            {
                "type": "response.done",
                "response": {"status_details": {"error": {"retry_after": 13.1}}},
            },
            14,
        ),
    ],
)
def test_realtime_retry_hints(event, expected):
    session = team_voice.TeamSession(
        "ws://local", None, None, "", lambda *_: None, speaker=None
    )
    with pytest.raises(team_voice.RetryAfter) as exc:
        asyncio.run(session.handle(event))
    assert exc.value.delay == expected


def test_retry_after_http_date_and_invalid_values(monkeypatch):
    monkeypatch.setattr(team_voice.time, "time", lambda: 0)
    assert team_voice.cooldown_seconds("Thu, 01 Jan 1970 00:02:00 GMT") == 120
    assert team_voice.cooldown_seconds("invalid") == 60


def test_show_page_for_lead_and_developer(tmp_path, monkeypatch):
    team = Team(tmp_path)
    team.configure([dict(name="Dev", role="Developer", parent="Ari")])
    link = team_voice.VoiceLink(team, "ws://local", MODELS, [])
    link.audio = Mock()
    launch = Mock(return_value=True)
    monkeypatch.setattr(team_voice.webbrowser, "open_new_tab", launch)
    page = tmp_path / "index.html"
    page.write_text("<title>Matches</title>")
    other = tmp_path / "round #2.htm"
    other.touch()

    async def scenario():
        link.select("Ari")
        ari = link.connect(None)
        ari.on_event("heard", "Can you show me the index.html?")
        assert await ari.tools.call("show_page", {}) == {"sent_to_browser": page.name}
        launch.assert_called_once_with(page.as_uri())
        assert team.members["Ari"].history[-1]["text"] == str(page)
        link.select("Dev")
        dev = link.connect(None)
        assert "error" in await ari.tools.call("show_page", {})
        for path in (".", "index.html"):
            result = await dev.tools.call(
                "show_page", dict(path=path, locate_only=True)
            )
            assert result["location_in_transcript"] == str(tmp_path / path)
        launch.assert_called_once()
        assert "sent_to_browser" in await dev.tools.call(
            "show_page", dict(path=other.name)
        )
        launch.assert_called_with(other.as_uri())
        assert team.members["Dev"].history[-1]["text"] == str(other)
        assert not team.tasks and link.selected == "Dev"

    asyncio.run(scenario())


def test_show_page_rejects_invalid_targets_and_reports_failure(tmp_path, monkeypatch):
    root = tmp_path / "team"
    root.mkdir()
    outside = tmp_path / "outside.html"
    outside.touch()
    (root / "link.html").symlink_to(outside)
    (root / "script.sh").touch()
    (root / "index.html").touch()
    link = team_voice.VoiceLink(Team(root), "ws://local", MODELS, [])
    link.audio = Mock()
    link.select("Ari")
    session = link.connect(None)
    launch = Mock(return_value=False)
    monkeypatch.setattr(team_voice.webbrowser, "open_new_tab", launch)

    async def scenario():
        for path in (
            "../outside.html",
            str(outside),
            "link.html",
            "script.sh",
            "missing.html",
            "https://example.org",
            ".",
        ):
            assert "error" in await session.tools.call("show_page", dict(path=path))
        launch.assert_not_called()
        result = await session.tools.call("show_page", {})
        assert "launch failed" in result["error"]
        assert link.team.members["Ari"].history[-1]["text"] == str(root / "index.html")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "text",
    [
        "Can you cut this conversation?",
        "I don't want you to listen to me anymore.",
        "Yeah, please do not listen to me anymore.",
        "No, no, I want you to stop, uh, interacting with me. Like, do not reply anymore if you hear me say something.",
        "Why are you replying? I don't want you to reply.",
        "Ari, could you please hang up?",
        "Disconnect.",
        "Turn off my mic.",
        "Please stop listening to me.",
        "Pause voice",
        "End the call.",
    ],
)
def test_disconnect_request(text):
    assert team_voice.disconnect_requested(text, "Ari")


@pytest.mark.parametrize(
    "text",
    [
        "Don't disconnect.",
        "Do not stop listening.",
        "Tell Dev to stop replying.",
        "Can you add a hang up button?",
        "Stop the tournament.",
        "What happens when I say stop listening?",
    ],
)
def test_keep_voice_active(text):
    assert not team_voice.disconnect_requested(text, "Ari")


def test_disconnect_tool_blocks_late_events_and_mic(tmp_path):
    async def scenario():
        team = Team(tmp_path)
        team.configure([dict(name="Jo", role="Dev", parent="Ari")])
        link = team_voice.VoiceLink(team, "ws://local", MODELS, [])
        link.audio = Mock()
        link.select("Ari")
        old = link.connect(None)
        link.select("Jo")
        current = link.connect(None)
        current.ws = Mock()
        current.send_audio = AsyncMock()
        assert "error" in await old.tools.call("disconnect_voice", {})
        assert not link.stopped.is_set()
        link.audio.reset_mock()
        await current.tools.call("disconnect_voice", {})
        assert link.stopped.is_set() and link.session is None
        link.audio.clear.assert_called_once()
        await link.mic(b"late")
        current.send_audio.assert_not_awaited()
        current.on_event("heard", "private")
        current.on_audio(b"late", "id", 0)
        link.audio.play.assert_not_called()
        assert not team.members["Jo"].history

    asyncio.run(scenario())


def test_delegation_clarifies_target_without_traceback(tmp_path, caplog):
    async def scenario():
        run = AsyncMock(return_value='{"reply":"Reviewed"}')
        team = Team(tmp_path, run)
        team.configure(
            [
                dict(name="ClubBot", role="Reviewer", parent="Ari"),
                dict(name="Kai", role="Reviewer", parent="Ari"),
                dict(name="Sam", role="Tester", parent="Kai"),
            ]
        )
        link = team_voice.VoiceLink(team, "ws://local", MODELS, [])
        link.audio = Mock()
        link.select("Ari")
        session = link.connect(None)
        for target, reason in [
            ("the reviewer", "Multiple agents match"),
            ("Unknown", "No agent"),
            ("", "Specify one agent"),
            (None, "Specify one agent"),
        ]:
            result = await session.tools.call(
                "delegate_task", dict(name=target, task="Check")
            )
            assert reason in result["error"]
            assert "ClubBot, Kai, Sam" in result["error"]
            assert team.members["Ari"].history[-1] == dict(
                sender="System", text=result["error"]
            )
            assert not team.tasks
        result = await session.tools.call(
            "delegate_task", dict(name="Club Bot", task="Check")
        )
        assert result["started"] == "ClubBot"
        await asyncio.gather(*team.tasks)
        run.assert_awaited_once()
        link.select("Kai")
        session = link.connect(None)
        result = await session.tools.call(
            "delegate_task", dict(name="ClubBot", task="Check")
        )
        assert "does not report to Kai" in result["error"]
        assert "Reporting agents: Sam." in result["error"]
        assert not team.tasks
        assert not any(record.exc_info for record in caplog.records)

    asyncio.run(scenario())


def test_spaced_name_cannot_guess_between_similar_agents(tmp_path):
    team = Team(tmp_path)
    team.configure(
        [dict(name=name, role="Dev", parent="Ari") for name in ("SolBot", "Sol-Bot")]
    )
    with pytest.raises(ValueError, match="Multiple agents match"):
        team.resolve("Sol Bot")
    assert team.resolve("Sol-Bot").name == "Sol-Bot"
    assert team.resolve("solbot").name == "SolBot"
