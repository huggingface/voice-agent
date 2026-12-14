"""Offline tests for the voice team demo."""

import asyncio
import json
import re
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from voice_agent.team import BACKENDS, Team, create_app


def member(name, parent="Ari", model="Astra 6.3"):
    return dict(name=name, parent=parent, role="Developer", model=model)


def test_atomic_reporting_changes(tmp_path):
    team = Team(tmp_path)
    team.configure([member("Mina", "Kai"), member("Kai")])
    mina = team.members["Mina"]
    mina.session = "private"
    for invalid in [
        [member("Kai", "Mina")],
        [member("Jo"), member("Kai", "Missing")],
        [member("Kai", model="unknown")],
        [member("KAI")],
        [member("Ari")],
    ]:
        with pytest.raises(ValueError):
            team.configure(invalid)
        assert set(team.members) == {"Ari", "Mina", "Kai"}
    team.configure([member("Mina")])
    assert mina.parent == "Ari" and mina.session == "private"


def test_delegation_and_private_followups(tmp_path):
    calls = []

    async def run(m, workspace, prompt, progress):
        assert workspace == tmp_path
        calls.append((m.name, m.session, prompt))
        m.session = m.name + "-session"
        if m.name == "Ari":
            return json.dumps(
                dict(
                    reply="Starting",
                    changes=[
                        member("Jo"),
                        member("Sam"),
                        member("Kai"),
                        member("Mina", "Kai"),
                    ],
                    delegate={"Jo": "UI", "Sam": "API", "Kai": "Review and test"},
                )
            )
        if m.name == "Kai":
            return json.dumps(dict(reply="Checking", delegate={"Mina": "Test"}))
        return json.dumps(dict(reply="Done"))

    async def scenario():
        team = Team(tmp_path, run)
        team.submit(team.members["Ari"], "Build it")
        while team.tasks:
            await asyncio.sleep(0)
            await asyncio.gather(*team.tasks)
        assert {n for n, _, _ in calls} == set(team.members)
        assert team.members["Kai"].history[-1] == {"sender": "Mina", "text": "Done"}
        for name, msg in [("Mina", "marigold"), ("Jo", "other"), ("Mina", "recall")]:
            team.submit(team.members[name], msg)
            await asyncio.gather(*team.tasks)
        assert "marigold" not in calls[-2][2]
        assert calls[-1][1] == "Mina-session"
        assert "marigold" in calls[-1][2]

    asyncio.run(scenario())


def test_model_routes_and_context(monkeypatch, tmp_path):
    async def scenario():
        team = Team(tmp_path)
        ari = team.members["Ari"]
        for label, provider, model in [
            ("Astra 6.3", "codex", "gpt-6.3-astra"),
            ("Opus 5.5", "claude", "claude-opus-5-5"),
        ]:
            runner = AsyncMock()
            runner.run.return_value = dict(
                message='{"reply":"Hello"}', session_id="abc"
            )
            monkeypatch.setitem(BACKENDS, provider, lambda: runner)
            team.set_model(ari, label)
            assert ari.session is None
            team.submit(ari, "first" if provider == "codex" else "second")
            with pytest.raises(ValueError):
                team.set_model(ari, label)
            await asyncio.gather(*team.tasks)
            assert ari.session == "abc"
            assert runner.run.call_args.kwargs == {"model": model}
            assert "first" in runner.run.call_args.args[0]
            runner.close.assert_awaited_once()

    asyncio.run(scenario())


def test_reject_unrelated_delegation(tmp_path):
    async def scenario():
        team = Team(
            tmp_path,
            AsyncMock(return_value='{"reply":"Try","delegate":{"Sam":"work"}}'),
        )
        team.configure([member("Jo"), member("Sam")])
        team.submit(team.members["Jo"], "Go")
        await asyncio.gather(*team.tasks)
        assert not team.members["Sam"].history
        assert team.members["Jo"].history[-1]["sender"] == "Error"

    asyncio.run(scenario())


def test_local_api(tmp_path):
    async def scenario():
        team = Team(tmp_path)
        async with TestClient(TestServer(create_app(team, 8787))) as client:
            headers = {"Host": "127.0.0.1:8787"}
            assert (await client.get("/team", headers=headers)).status == 403
            html = await (await client.get("/", headers=headers)).text()
            headers["X-Team"] = re.search('name="team" content="([^"]+)"', html)[1]
            data = dict(name="Ari", model="Opus 5.5")
            for extra in [{"Origin": "https://example.org"}, {"Host": "example.org"}]:
                assert (
                    await client.post("/team", headers=headers | extra, json=data)
                ).status == 403
            assert team.members["Ari"].model == "Astra 6.3"
            assert (
                await client.post("/team", headers=headers, json=data)
            ).status == 200
            assert team.members["Ari"].model == "Opus 5.5"

    asyncio.run(scenario())


def test_terminal_is_local_bounded_and_separate_from_history(tmp_path):
    async def scenario():
        team = Team(tmp_path)
        team.configure([member("Rev")])
        rev = team.members["Rev"]
        for i in range(110):
            rev.trace(str(i), stream="task")
        rev.trace("echo hi", stream="tool", entry_id="t")
        rev.trace("hel", stream="output", entry_id="o", append=True)
        rev.trace("lo", stream="output", entry_id="o", append=True)
        assert rev.terminal[-1]["text"] == "hello"
        rev.trace("\x1b[31mhello!\x1b[0m", stream="output", entry_id="o")
        rev.trace("private", stream="reasoning")
        assert len(rev.terminal) == 100
        assert rev.terminal[-1]["text"] == "hello!"
        assert not rev.history
        async with TestClient(TestServer(create_app(team, 8787))) as client:
            headers = {"Host": "127.0.0.1:8787"}
            endpoint = "/terminal?name=Rev"
            assert (await client.get(endpoint, headers=headers)).status == 403
            html = await (await client.get("/", headers=headers)).text()
            headers["X-Team"] = re.search('name="team" content="([^"]+)"', html)[1]
            assert (
                await (await client.get(endpoint, headers=headers)).json()
                == rev.terminal
            )
            assert (
                await (await client.get("/terminal?name=Ari", headers=headers)).json()
                == []
            )
            assert (await client.post(endpoint, headers=headers)).status == 405
            assert (
                "echo hi"
                not in await (await client.get("/team", headers=headers)).text()
            )

    asyncio.run(scenario())
