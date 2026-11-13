"""Latency improvements must preserve fresh, attributable review evidence."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock, patch

from voice_agent.app import App
from voice_agent.work_context import SavedChats, WorkContext, brief_pr, live_chat, read_pull_request

CHAT = "01900000-0000-7000-8000-000000000001"


def test_briefing_reuses_concurrent_work_and_returns_isolated_results():
    async def run():
        context = WorkContext()
        entered, release = asyncio.Event(), asyncio.Event()

        async def build(*args):
            entered.set()
            await release.wait()
            return {"items": [{"title": "Review PR"}], "errors": [], "pull_requests": []}

        context._build_briefing = AsyncMock(side_effect=build)
        first = asyncio.create_task(context.briefing(project="speech-to-speech"))
        await entered.wait()
        second = asyncio.create_task(context.briefing(project="SPEECH-TO-SPEECH"))
        await asyncio.sleep(0)
        release.set()
        a, b = await asyncio.gather(first, second)
        context._build_briefing.assert_awaited_once()
        a["items"][0]["title"] = "Changed by caller"
        assert b["items"][0]["title"] == "Review PR"
        cached = await context.briefing(project="speech-to-speech")
        assert cached["items"][0]["title"] == "Review PR"
        context._build_briefing.assert_awaited_once()
        context.invalidate()
        await context.briefing(project="speech-to-speech")
        assert context._build_briefing.await_count == 2

    asyncio.run(asyncio.wait_for(run(), 2))


def test_briefing_cache_expires_and_does_not_cache_incomplete_checks():
    async def run():
        context = WorkContext()
        context._build_briefing = AsyncMock(return_value={"items": [], "errors": [], "pull_requests": []})
        with patch("voice_agent.work_context.BRIEFING_CACHE_SECONDS", 0):
            await context.briefing()
            await context.briefing()
        assert context._build_briefing.await_count == 2
        context.invalidate()
        context._build_briefing.return_value = {"items": [], "errors": [], "pull_requests": [{"verified": False}]}
        await context.briefing()
        await context.briefing()
        assert context._build_briefing.await_count == 4

    asyncio.run(run())


def test_cancelling_one_briefing_does_not_cancel_another_waiter():
    async def run():
        context = WorkContext()
        entered, release = asyncio.Event(), asyncio.Event()
        closed = asyncio.Event()

        async def build(*args):
            entered.set()
            try:
                await release.wait()
                return {"items": []}
            finally:
                closed.set()

        context._build_briefing = AsyncMock(side_effect=build)
        first = asyncio.create_task(context.briefing())
        await entered.wait()
        second = asyncio.create_task(context.briefing())
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        assert not closed.is_set()
        release.set()
        assert await second == {"items": []}
        context._build_briefing.assert_awaited_once()
        assert not context._inflight

    asyncio.run(asyncio.wait_for(run(), 2))


def test_last_cancelled_waiter_cleans_up_the_source_lookup():
    async def run():
        context = WorkContext()
        entered, closed = asyncio.Event(), asyncio.Event()

        async def build(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

        context._build_briefing = build
        task = asyncio.create_task(context.briefing())
        await entered.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert closed.is_set() and not context._inflight and not context._briefings

    asyncio.run(asyncio.wait_for(run(), 2))


def test_saved_history_overlaps_live_probe_and_reuses_list_metadata():
    async def run():
        live_started = asyncio.Event()

        async def lookup(method, params):
            assert method == "thread/turns/list"  # No redundant metadata read.
            await live_started.wait()
            return {"data": [], "nextCursor": None}

        async def live(*args, **kwargs):
            live_started.set()
            return {"status": {"type": "active"}, "pending": [], "turns": []}

        backend = Mock(_call=AsyncMock(side_effect=lookup))
        metadata = {"id": CHAT, "name": "Review", "cwd": "/repo", "updatedAt": 100}
        with patch("voice_agent.work_context.live_chat", side_effect=live) as probe:
            result = await SavedChats(backend).read(CHAT, metadata=metadata, live_timeout=0.35)
        assert result["status_source"] == "desktop_live"
        probe.assert_awaited_once_with(CHAT, timeout=0.35)
        assert result["thread_id"] == CHAT

    asyncio.run(asyncio.wait_for(run(), 2))


def test_unopened_chat_has_a_short_explicit_probe_budget():
    async def run():
        connection = Mock(connect=AsyncMock(), close=AsyncMock())

        async def unavailable(*args, **kwargs):
            await asyncio.Event().wait()

        connection.request = unavailable
        with patch("voice_agent.work_context.DesktopConnection", return_value=connection):
            assert await live_chat(CHAT, timeout=0.02) is None
        connection.close.assert_awaited_once()

    asyncio.run(asyncio.wait_for(run(), 0.5))


def test_compact_pr_retains_fresh_status_and_review_provenance():
    original = {"url": "https://github.com/example/repo/pull/1", "verified": True, "state": "OPEN",
                "checked_at": "2026-11-05T10:00:00+01:00", "headRefOid": "head", "checks_status": "failing", "total_checks": 20,
                "reviews": [{"author": "reviewer", "state": "CHANGES_REQUESTED", "on_current_head": True,
                             "body": "Fix the bug " + "x" * 2000}] * 6,
                "recent_comments": [{"author": "agent", "body": "Review report " + "x" * 2000}] * 4,
                "checks": [{"name": "tests", "status": "FAILURE"}] + [{"name": f"lint{i}", "status": "SUCCESS"} for i in range(14)]}
    compact = brief_pr(original)
    assert compact["checked_at"] == original["checked_at"]
    assert compact["checks_status"] == "failing" and compact["total_checks"] == 20
    assert compact["checks"][0]["name"] == "tests"
    assert compact["reviews"][0]["on_current_head"]
    assert len(json.dumps(compact)) < len(json.dumps(original)) / 4
    assert len(original["reviews"]) == 6  # The detailed result remains intact.


def test_briefing_shows_verified_links_without_another_model_tool_call():
    async def run():
        verified = "https://github.com/example/repo/pull/1"
        context = Mock(briefing=AsyncMock(return_value={"items": [], "pull_requests": [
            {"url": verified, "title": "Fix reconnect", "verified": True},
            {"url": "https://github.com/example/repo/pull/2", "verified": False}]}))
        with patch("voice_agent.work_context.WorkContext", return_value=context):
            app = App("ws://unused", None, jobs=Mock(), agents=["codex"], codex_app=True)
        app.face.send = AsyncMock()
        result = await app.tools.call("get_work_briefing", {})
        assert result["links_shown"] is True
        assert app.face.send.await_count == 2
        assert app.face.send.await_args_list[0].kwargs["text"] == "Checking your Codex chats and reviews…"
        app.face.send.assert_awaited_with(type="bubble", text="Recent Codex work",
                                         links=[{"title": "Fix reconnect", "url": verified}])

    asyncio.run(run())


def test_briefing_shows_progress_before_lookup_finishes():
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def lookup(**kwargs):
            entered.set()
            await release.wait()
            return {"items": [], "pull_requests": []}

        context = Mock(briefing=AsyncMock(side_effect=lookup))
        with patch("voice_agent.work_context.WorkContext", return_value=context):
            app = App("ws://unused", None, jobs=Mock(), agents=["codex"], codex_app=True)
        app.face.send = AsyncMock()
        task = asyncio.create_task(app.tools.call("get_work_briefing", {}))
        try:
            await entered.wait()
            assert not task.done()
            app.face.send.assert_awaited_once_with(type="bubble", text="Checking your Codex chats and reviews…", links=[])
            release.set()
            result = await task
            assert result["links_shown"]
            assert app.face.send.await_args_list[-1].kwargs["text"] == "Recent Codex work"
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 2))


def test_failed_lookup_replaces_the_progress_notice():
    async def run():
        context = Mock(briefing=AsyncMock(side_effect=RuntimeError("Desktop unavailable")))
        with patch("voice_agent.work_context.WorkContext", return_value=context):
            app = App("ws://unused", None, jobs=Mock(), agents=["codex"], codex_app=True)
        app.face.send = AsyncMock()
        result = await app.tools.call("get_work_briefing", {})
        assert "Desktop unavailable" in result["error"]
        assert "couldn't finish" in app.face.send.await_args_list[-1].kwargs["text"]

    asyncio.run(run())


def test_a_failed_check_is_not_truncated_behind_passing_checks():
    async def run():
        data = {"url": "https://github.com/example/repo/pull/1", "state": "OPEN",
                "statusCheckRollup": [{"name": str(i), "conclusion": "SUCCESS"} for i in range(19)]
                                     + [{"name": "regression", "conclusion": "FAILURE"}]}
        process = Mock(communicate=AsyncMock(return_value=(json.dumps(data).encode(), b"")), returncode=0)
        with patch("voice_agent.work_context.shutil.which", return_value="/bin/gh"), \
             patch("voice_agent.work_context.asyncio.create_subprocess_exec", AsyncMock(return_value=process)):
            result = await read_pull_request(data["url"])
        assert result["total_checks"] == 20 and result["checks_status"] == "failing"
        assert result["checks"][0]["name"] == "regression"
        assert brief_pr(result)["checks"][0]["name"] == "regression"

    asyncio.run(run())
