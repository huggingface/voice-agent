"""Opening/selecting a chat must keep later work in that native session."""

import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest

from voice_agent.app import App
from voice_agent.jobs import JobManager
from voice_agent.jobs.codex_app import CodexAppBackend

FIRST = "01900000-0000-7000-8000-000000000001"
SECOND = "01900000-0000-7000-8000-000000000002"


def make_app(tmp_path):
    async def read(thread_id, **kwargs):
        return {"thread_id": thread_id, "cwd": str(tmp_path), "title": "Existing work " + thread_id[-1],
                "chat_url": f"codex://threads/{thread_id}", "turns": [], "live_status": {"type": "idle"}}

    work = Mock(read_chat=AsyncMock(side_effect=read))
    jobs = Mock(start_agent=AsyncMock(return_value={"job_id": "fresh"}),
                continue_session=AsyncMock(return_value={"job_id": "continued", "accepted": True, "delivery": "queued"}),
                queue_followup=AsyncMock(return_value={"job_id": "continued", "delivery": "queued"}),
                get_status=AsyncMock(return_value={"agent": "codex", "session_id": FIRST}))
    with patch("voice_agent.work_context.WorkContext", return_value=work):
        app = App("ws://unused", None, agents=["codex"], jobs=jobs, codex_app=True)
    app.face.send = AsyncMock()
    return app, work, jobs


def test_open_then_request_pr_continues_selected_chat_even_via_start_tool(tmp_path):
    async def run():
        app, work, jobs = make_app(tmp_path)
        app.current_job = "unrelated-old-job"
        with patch("voice_agent.app.asyncio.create_subprocess_exec", AsyncMock(return_value=Mock(wait=AsyncMock(return_value=0)))):
            opened = await app.tools.call("open_codex_chat", {"thread_id": FIRST})
        assert opened["selected_thread_id"] == FIRST and app.current_job is None
        jobs.continue_session.assert_not_awaited()  # Opening alone sends nothing.
        for tool, args in (("continue_codex_chat", {"text": "Create a PR for this work"}),
                           ("start_agent", {"agent": "codex", "task": "Create a PR for this work"})):
            result = await app.tools.call(tool, args)
            assert result["thread_id"] == FIRST and result["job_id"] == "continued"
            jobs.continue_session.assert_awaited_with("codex", "Create a PR for this work", FIRST, str(tmp_path))
        jobs.start_agent.assert_not_awaited()
        assert app.current_job == "continued"

    asyncio.run(run())


def test_new_chat_is_explicit_and_reading_does_not_change_selection(tmp_path):
    async def run():
        app, work, jobs = make_app(tmp_path)
        app.selected_codex_chat = await work.read_chat(FIRST)
        await app.tools.call("read_codex_chat", {"thread_id": SECOND})
        assert app.selected_codex_chat["thread_id"] == FIRST
        result = await app.tools.call("continue_codex_chat", {"thread_id": SECOND, "text": "Run its tests"})
        assert result["thread_id"] == SECOND
        assert app.selected_codex_chat["thread_id"] == SECOND
        result = await app.tools.call("start_agent", {"agent": "codex", "task": "New website", "new_chat": True})
        assert result["job_id"] == "fresh" and app.selected_codex_chat is None
        jobs.start_agent.assert_awaited_once_with("codex", "New website", cwd=None)

    asyncio.run(run())


def test_current_voice_job_is_reused_without_an_explicit_selection(tmp_path):
    async def run():
        app, work, jobs = make_app(tmp_path)
        app.current_job = "continued"
        result = await app.tools.call("start_agent", {"agent": "codex", "task": "Create a PR for that work"})
        assert result["job_id"] == "continued"
        jobs.queue_followup.assert_awaited_once_with("continued", "Create a PR for that work")
        jobs.start_agent.assert_not_awaited()

    asyncio.run(run())


def test_generic_chat_link_selects_target_and_failed_send_never_creates_chat(tmp_path):
    async def run():
        app, work, jobs = make_app(tmp_path)
        with patch("voice_agent.app.asyncio.create_subprocess_exec", AsyncMock(return_value=Mock(wait=AsyncMock(return_value=0)))):
            await app.tools.call("open_artifact", {"target": f"codex://threads/{FIRST}"})
        assert app.selected_codex_chat["thread_id"] == FIRST
        jobs.continue_session.side_effect = RuntimeError("Desktop unavailable")
        result = await app.tools.call("start_agent", {"agent": "codex", "task": "Create the PR"})
        assert "Desktop unavailable" in result["error"]
        jobs.start_agent.assert_not_awaited()
        app.selected_codex_chat = None
        app.current_job = None
        result = await app.tools.call("continue_codex_chat", {"text": "Create the PR"})
        assert "Choose an existing" in result["error"]
        jobs.start_agent.assert_not_awaited()

    asyncio.run(run())


def test_switch_and_send_are_serialized_and_queue_targets_selection(tmp_path):
    async def run():
        app, work, jobs = make_app(tmp_path)
        app.selected_codex_chat = await work.read_chat(FIRST)
        app.current_job = "old-chat-job"
        opening, release = asyncio.Event(), asyncio.Event()
        original = work.read_chat.side_effect

        async def read(thread_id, **kwargs):
            if thread_id == SECOND:
                opening.set()
                await release.wait()
            return await original(thread_id, **kwargs)

        work.read_chat.side_effect = read
        with patch("voice_agent.app.asyncio.create_subprocess_exec", AsyncMock(return_value=Mock(wait=AsyncMock(return_value=0)))):
            opened = asyncio.create_task(app.tools.call("open_codex_chat", {"thread_id": SECOND}))
            await opening.wait()
            instruction = asyncio.create_task(app.tools.call("queue_followup", {"text": "Create its PR"}))
            await asyncio.sleep(0)
            jobs.continue_session.assert_not_awaited()
            release.set()
            await opened
            result = await instruction
        assert result["thread_id"] == SECOND
        jobs.continue_session.assert_awaited_once_with("codex", "Create its PR", SECOND, str(tmp_path))

    asyncio.run(asyncio.wait_for(run(), 2))


@pytest.mark.parametrize("has_previous_selection", [False, True])
def test_start_waits_for_open_chat_before_choosing_its_target(tmp_path, has_previous_selection):
    async def run():
        app, work, jobs = make_app(tmp_path)
        if has_previous_selection:
            app.selected_codex_chat = await work.read_chat(FIRST)
        opening, release = asyncio.Event(), asyncio.Event()
        original = work.read_chat.side_effect

        async def read(thread_id, **kwargs):
            if thread_id == SECOND:
                opening.set()
                await release.wait()
            return await original(thread_id, **kwargs)

        work.read_chat.side_effect = read
        with patch("voice_agent.app.asyncio.create_subprocess_exec", AsyncMock(return_value=Mock(wait=AsyncMock(return_value=0)))):
            opened = asyncio.create_task(app.tools.call("open_codex_chat", {"thread_id": SECOND}))
            await opening.wait()
            instruction = asyncio.create_task(app.tools.call("start_agent", {"agent": "codex", "task": "Create its PR"}))
            try:
                await asyncio.sleep(0)
                assert not instruction.done()
                jobs.start_agent.assert_not_awaited()
                jobs.continue_session.assert_not_awaited()
            finally:
                release.set()
                await asyncio.gather(opened, instruction)
        assert (await instruction)["thread_id"] == SECOND
        jobs.continue_session.assert_awaited_once_with("codex", "Create its PR", SECOND, str(tmp_path))
        jobs.start_agent.assert_not_awaited()
    asyncio.run(asyncio.wait_for(run(), 2))


def test_manager_attaches_once_and_preserves_session_and_folder(tmp_path):
    async def run():
        recorded, ready, finish = [], asyncio.Event(), asyncio.Event()

        class Agent:
            async def run(self, prompt, cwd, session_id, emit):
                recorded.append((prompt, cwd, session_id))
                await emit("job_input")
                ready.set()
                await finish.wait()
                return {"session_id": session_id, "state": "completed", "message": "Done"}

            async def close(self):
                pass

            async def interrupt(self):
                finish.set()

        folder = tmp_path / "original-repo"
        folder.mkdir()
        jobs = JobManager(tmp_path / "jobs", backends={"codex": Agent})
        try:
            first, second = await asyncio.gather(jobs.continue_session("codex", "Create PR", FIRST, str(folder)),
                                                 jobs.continue_session("codex", "Review PR", FIRST, str(folder)))
            assert first["job_id"] == second["job_id"]
            assert len((await jobs.get_status())["jobs"]) == 1
            await ready.wait()
            assert recorded[0] == ("Create PR", str(folder), FIRST)
            finish.set()
            while (await jobs.events.get())["type"] != "job_done":
                pass
            assert recorded == [("Create PR", str(folder), FIRST), ("Review PR", str(folder), FIRST)]
            assert (await jobs.get_status(first["job_id"]))["session_id"] == FIRST
            with pytest.raises(ValueError, match="folder"):
                await jobs.continue_session("codex", "Create PR", SECOND, str(folder / "missing"))
        finally:
            await jobs.close()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_busy_external_chat_finishes_before_queued_instruction_is_sent():
    async def run():
        backend = CodexAppBackend()
        backend.connection = Mock(close=AsyncMock())
        backend.thread = FIRST
        old = {"turnId": "old", "status": "inProgress", "items": []}
        backend.state = {"turns": [old]}
        seen = []

        async def control(method, **params):
            assert old["status"] == "completed"
            assert method == "thread-follower-start-turn"
            request = params["turnStart"]["request"]
            assert request["threadId"] == FIRST
            seen.append(request["input"][0]["text"])
            backend.state["turns"].append({"turnId": "own", "status": "inProgress", "params": request, "items": []})
            return {"result": {"turn": {"id": "own"}}}

        async def update():
            if old["status"] == "inProgress":
                assert not backend._running  # We do not own/interfere with the original turn.
                old["status"] = "completed"
            else:
                backend.state["turns"][-1]["status"] = "completed"

        backend._control, backend._update = control, update
        backend._new_thread = AsyncMock()
        result = await backend.run("Create a PR for this work", "/original-repo", FIRST, AsyncMock())
        assert result["session_id"] == FIRST and seen == ["Create a PR for this work"]
        backend._new_thread.assert_not_awaited()

    asyncio.run(run())


def test_cancelling_queued_external_followup_does_not_interrupt_original_turn():
    async def run():
        backend = CodexAppBackend()
        backend.connection = Mock(close=AsyncMock())
        backend.thread = FIRST
        backend.state = {"turns": [{"turnId": "external", "status": "inProgress", "items": []}]}
        waiting = asyncio.Event()

        async def update():
            waiting.set()
            await asyncio.Event().wait()

        backend._control, backend._update = AsyncMock(), update
        task = asyncio.create_task(backend.run("Create PR afterwards", "/repo", FIRST, AsyncMock()))
        await waiting.wait()
        await backend.interrupt()
        backend._control.assert_not_awaited()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert backend.connection is None

    asyncio.run(asyncio.wait_for(run(), 2))


@pytest.mark.parametrize("status", ["failed", "interrupted"])
def test_failed_external_turn_leaves_followup_unsent(status):
    async def run():
        backend = CodexAppBackend()
        backend.connection = Mock(close=AsyncMock())
        backend.thread = FIRST
        old = {"turnId": "external", "status": "inProgress", "items": []}
        backend.state = {"turns": [old]}

        async def update():
            old["status"] = status

        backend._control, backend._update = AsyncMock(), update
        emit = AsyncMock()
        with pytest.raises(RuntimeError, match="instruction was not sent"):
            await backend.run("Create PR afterwards", "/repo", FIRST, emit)
        backend._control.assert_not_awaited()
        assert not any(call.args[0] == "job_input" for call in emit.call_args_list)
        assert backend.connection is None

    asyncio.run(run())
