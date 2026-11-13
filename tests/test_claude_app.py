"""Desktop IDs, public history, exact-chat routing and native peer delivery."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import AsyncMock, Mock, patch
import uuid

import pytest

from voice_agent.app import App
from voice_agent.claude_context import ClaudeDesktopStore, ClaudeSavedChats, ClaudeWorkContext, chat_url, public_input
from voice_agent.jobs.claude_app import ClaudeAppBackend, PeerInbox
from voice_agent.jobs import JobManager

FIRST = "local_" + str(uuid.UUID(int=1))
SECOND = "local_" + str(uuid.UUID(int=2))
CLI = str(uuid.UUID(int=3))
PR = "https://github.com/example/project/pull/12"


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def row(kind, ident, parent=None, text="", stop=None, **extra):
    return {"parentUuid": parent, "message": {"type": "message", "content": [{"type": "text", "text": text}],
                                              "stop_reason": stop},
            "type": kind, "uuid": ident, "timestamp": "2026-11-05T01:00:00Z", **extra}


def append(path, *rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        for value in rows:
            stream.write(json.dumps(value) + "\n")


def fixture_store(tmp_path):
    store = ClaudeDesktopStore(tmp_path / "desktop", tmp_path / "config")
    session = {"sessionId": FIRST, "cliSessionId": CLI, "title": "Project task", "cwd": str(tmp_path),
               "originCwd": str(tmp_path / "project"), "lastActivityAt": 1793840400000, "isArchived": False}
    write_json(store.desktop_root / "account/org" / (FIRST + ".json"), session)
    path = store.config_root / "projects/encoded-project" / (CLI + ".jsonl")
    append(path, row("user", "u", text="Fix this issue"),
           row("assistant", "a", "u", "Done: " + PR, "end_turn"))
    return store, session, path


def test_desktop_listing_is_global_recent_and_keeps_local_and_cli_ids_distinct(tmp_path):
    async def run():
        store, session, _ = fixture_store(tmp_path)
        write_json(store.desktop_root / "other-account" / (SECOND + ".json"), {
            **session, "sessionId": SECOND, "title": "Other project", "lastActivityAt": session["lastActivityAt"] + 1})
        reader = ClaudeSavedChats(store)
        first = await reader.list(limit=1)
        second = await reader.list(limit=1, cursor=first["next_cursor"])
        assert first["threads"][0]["id"] == SECOND
        assert second["threads"][0]["id"] == FIRST and second["next_cursor"] is None
        assert (await reader.list(query="PROJECT TASK"))["threads"][0]["id"] == FIRST
        assert (await reader.list(archived=True))["threads"] == []
        chat = await reader.read(FIRST)
        assert chat["thread_id"] == FIRST and CLI not in chat["chat_url"]
        assert chat["project"] == "project" and chat["links"] == [PR]
        assert chat["turns"][0]["status"] == "completed"
        with pytest.raises(ValueError):
            await reader.read(CLI)
        with pytest.raises(ValueError):
            store.get("../private")
    asyncio.run(run())


def test_public_history_follows_branch_and_paginates_without_private_blocks(tmp_path):
    async def run():
        store, _, path = fixture_store(tmp_path)
        append(path, row("assistant", "abandoned", "u", "ABANDONED BRANCH", "end_turn"),
               row("user", "u2", "a", "Run the tests"),
               {**row("assistant", "tool", "u2"), "message": {"content": [
                   {"type": "thinking", "thinking": "PRIVATE REASONING"},
                   {"type": "tool_use", "input": {"secret": "PRIVATE TOOL"}}], "stop_reason": "tool_use"}},
               row("user", "result", "tool", isMeta=True),
               row("assistant", "a2", "result", "Tests passed", "end_turn"))
        reader = ClaudeSavedChats(store)
        newest = await reader.read(FIRST, limit=1)
        older = await reader.read(FIRST, limit=1, cursor=newest["next_cursor"])
        assert newest["turns"][0]["turn_id"] == "u2"
        assert older["turns"][0]["turn_id"] == "u"
        assert older["next_cursor"] is None
        assert "PRIVATE" not in json.dumps(newest) and "ABANDONED" not in json.dumps(older)
    asyncio.run(run())


def test_peer_messages_are_public_inputs_even_when_native_harness_marks_them_meta(tmp_path):
    async def run():
        store, _, path = fixture_store(tmp_path)
        peer = row("user", "peer", "a", "<cross-session-message>Run tests</cross-session-message>",
                   isMeta=True, origin={"kind": "peer"})
        assert public_input(peer) and not public_input(row("user", "hidden", text="INTERNAL", isMeta=True))
        append(path, peer, row("assistant", "reply", "peer", "Tests passed", "end_turn"))
        result = await ClaudeSavedChats(store).read(FIRST, limit=1)
        assert result["turns"][0]["messages"][0]["source"] == "peer_message"
    asyncio.run(run())


def test_claude_briefing_reuses_pr_verification_and_does_not_start_work(tmp_path):
    async def run():
        store, _, _ = fixture_store(tmp_path)
        with patch("voice_agent.work_context.read_pull_request", AsyncMock(return_value={
                "url": PR, "verified": True, "state": "OPEN", "isDraft": False})), \
             patch("voice_agent.work_context.local_now", return_value=__import__('datetime').datetime.fromisoformat("2026-11-05T10:00:00+01:00")):
            result = await ClaudeWorkContext(store).briefing()
        assert result["activity"][0]["thread_id"] == FIRST
        assert result["items"][0]["priority"] == 2 and result["pull_requests"][0]["url"] == PR
        assert "Claude" in result["scope"]
    asyncio.run(run())


def make_app(tmp_path, both=False):
    chat = {"thread_id": FIRST, "cwd": str(tmp_path), "title": "Existing Claude work", "chat_url": chat_url(FIRST)}
    work = Mock(read_chat=AsyncMock(return_value=chat), list_chats=AsyncMock(), briefing=AsyncMock(return_value={
        "items": [], "activity": [], "errors": [], "pull_requests": [], "scope": "Claude"}))
    jobs = Mock(continue_session=AsyncMock(return_value={"job_id": "existing", "delivery": "queued"}),
                start_agent=AsyncMock(return_value={"job_id": "new"}), get_status=AsyncMock(return_value={"agent": "claude"}),
                stop_agent=AsyncMock(return_value={"job_id": "existing", "state": "disconnected"}))
    with patch("voice_agent.claude_context.ClaudeWorkContext", return_value=work):
        app = App("ws://unused", None, jobs=jobs, agents=["claude", "codex"], claude_app=True, codex_app=both)
    app.face.send = AsyncMock()
    return app, work, jobs


def test_selected_claude_chat_receives_followup_instead_of_new_chat(tmp_path):
    async def run():
        app, _, jobs = make_app(tmp_path)
        with patch("voice_agent.app.asyncio.create_subprocess_exec", AsyncMock(return_value=Mock(wait=AsyncMock(return_value=0)))):
            await app.tools.call("open_artifact", {"target": chat_url(FIRST)})
        jobs.continue_session.assert_not_awaited()
        for tool, args in [("start_agent", {"agent": "claude", "task": "Create a PR"}),
                           ("continue_claude_chat", {"text": "Create a PR"})]:
            result = await app.tools.call(tool, args)
            assert result["thread_id"] == FIRST
            jobs.continue_session.assert_awaited_with("claude", "Create a PR", FIRST, str(tmp_path))
        jobs.start_agent.assert_not_awaited()
        assert "click Send" in app.session.instructions
        stopped = await app.tools.call("stop_agent", {})
        assert stopped["pending_instructions_cancelled"] and not stopped["desktop_work_stopped"]
        jobs.stop_agent.assert_awaited_once_with("existing")
        jobs.continue_session.side_effect = RuntimeError("Unavailable")
        assert "error" in await app.tools.call("continue_claude_chat", {"text": "Retry"})
        jobs.start_agent.assert_not_awaited()
    asyncio.run(run())


def test_both_app_modes_keep_targets_separate_and_briefing_survives_one_source_failure(tmp_path):
    async def run():
        app, work, jobs = make_app(tmp_path, both=True)
        app.selected_codex_chat = {"thread_id": "codex-chat"}
        with patch("voice_agent.app.asyncio.create_subprocess_exec", AsyncMock(return_value=Mock(wait=AsyncMock(return_value=0)))):
            await app.tools.call("open_claude_chat", {"thread_id": FIRST})
        assert app.selected_codex_chat is None and app.selected_claude_chat["thread_id"] == FIRST
        wrong_app = await app.tools.call("start_agent", {"agent": "codex", "task": "Create a PR for this work"})
        assert "selected chat belongs to claude" in wrong_app["error"]
        jobs.start_agent.assert_not_awaited()
        app.work_contexts["codex"] = Mock(briefing=AsyncMock(side_effect=RuntimeError("Codex closed")))
        result = await app.tools.call("get_work_briefing", {})
        assert result["links_shown"] and result["sources"][0]["agent"] == "claude"
        assert result["errors"][0]["agent"] == "codex"
        assert app.face.send.await_args_list[0].kwargs["text"] == "Checking your Codex and Claude Code chats and reviews…"
        await app.tools.call("start_agent", {"agent": "claude", "task": "Separate task", "new_chat": True})
        assert app.selected_claude_chat is None
        jobs.start_agent.assert_awaited_once()
    asyncio.run(run())


def test_peer_transport_authenticates_as_peer_and_correlates_receipts(tmp_path):
    async def run():
        directory = Path(tempfile.mkdtemp(prefix="voice-peer-", dir="/tmp"))
        path = directory / "123.sock"
        received, done = [], asyncio.Event()

        async def receive(reader, writer):
            received.append(json.loads(await reader.readline()))
            received.append(json.loads(await reader.readline()))
            frame = received[1]
            reply = frame["from"].removeprefix("uds:")
            _, response = await asyncio.open_unix_connection(reply)
            response.write((json.dumps({"type": "control", "action": "peer_message_status", "status": "held",
                            "orig_msg_id": frame["msg_id"], "from": "uds:" + str(path)}) + "\n").encode())
            await response.drain()
            response.close()
            writer.close()
            done.set()

        server = await asyncio.start_unix_server(receive, path=str(path))
        path.chmod(0o600)
        key = tmp_path / "sessions" / ("123." + hashlib.sha256(str(path).encode()).hexdigest() + ".key")
        write_json(key, {"peerToken": "test-peer-capability", "procStart": "start"})
        key.chmod(0o600)
        inbox = PeerInbox(tmp_path)
        try:
            proc = Mock(returncode=0, communicate=AsyncMock(return_value=(b"start\n", b"")))
            with patch("voice_agent.jobs.claude_app.asyncio.create_subprocess_exec", AsyncMock(return_value=proc)):
                await inbox.send({"pid": 123, "messagingSocketPath": str(path), "procStart": "start"}, "Run tests")
            await asyncio.wait_for(done.wait(), 1)
            assert received[0] == {"type": "auth", "token": "test-peer-capability"}
            assert 'from-name="Voice agent" from-mode="default"' in received[1]["message"]["content"]
            assert received[1]["priority"] == "next"
            assert await asyncio.wait_for(inbox.receipts.get(), 1) == "held"
            own_path = inbox.path
        finally:
            await inbox.close()
            server.close()
            await server.wait_closed()
        assert not own_path.exists() and path.exists()
        path.unlink()
        directory.rmdir()
    asyncio.run(run())


def test_backend_continues_only_exact_desktop_session_and_confirms_correlated_turn(tmp_path):
    async def run():
        store, session, path = fixture_store(tmp_path)
        store.live = Mock(return_value={"status": "idle", "hostSessionId": FIRST})
        events, sent = [], []

        class Inbox:
            message_id = "request"
            def __init__(self, root): self.receipts = asyncio.Queue()
            async def send(self, peer, text):
                sent.append((peer, text))
                append(path, row("user", "peer", "a", text, isMeta=True, origin={"kind": "peer"}),
                       row("assistant", "result", "peer", "PR created", "end_turn"))
            async def close(self): pass

        async def emit(kind, message="", **extra): events.append((kind, message, extra))
        with patch("voice_agent.jobs.claude_app.open_url", AsyncMock()) as opened, \
             patch("voice_agent.jobs.claude_app.PeerInbox", Inbox):
            backend = ClaudeAppBackend(store)
            result = await backend.run("Create a PR", str(tmp_path), FIRST, emit)
        assert result == {"state": "completed", "session_id": FIRST, "message": "PR created"}
        assert len(sent) == 1 and "Create a PR" in sent[0][1]
        assert any(e[0] == "job_input" for e in events)
        opened.assert_awaited_once_with(chat_url(FIRST))
        with pytest.raises(ValueError):
            await backend.steer("Stop")
        with pytest.raises(ValueError):
            await backend.interrupt()
    asyncio.run(run())


def test_cancel_while_waiting_does_not_send_or_interrupt_external_work(tmp_path):
    async def run():
        store, _, _ = fixture_store(tmp_path)
        store.live = Mock(return_value={"status": "busy"})
        waiting = asyncio.Event()
        async def emit(kind, message="", **extra):
            if "Waiting for the current" in message: waiting.set()
        with patch("voice_agent.jobs.claude_app.open_url", AsyncMock()), \
             patch("voice_agent.jobs.claude_app.PeerInbox") as inbox:
            task = asyncio.create_task(ClaudeAppBackend(store).run("Create a PR", str(tmp_path), FIRST, emit))
            await asyncio.wait_for(waiting.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError): await task
            inbox.assert_not_called()
    asyncio.run(run())


def test_voice_stop_cancels_instruction_waiting_for_busy_claude_chat(tmp_path):
    async def run():
        store, session, _ = fixture_store(tmp_path)
        store.live = Mock(return_value={"status": "busy"})
        backend = ClaudeAppBackend(store)
        backend.poll_seconds = 0.001
        backend.interrupt = AsyncMock()
        jobs = JobManager(tmp_path / "jobs", backends={"claude": lambda: backend})
        app = App("ws://unused", None, jobs=jobs, agents=["claude"], claude_app=True)
        app.face.send = AsyncMock()
        app.work_contexts["claude"].read_chat = AsyncMock(return_value={
            "thread_id": FIRST, "title": session["title"], "cwd": str(tmp_path), "chat_url": chat_url(FIRST)})
        with patch("voice_agent.jobs.claude_app.open_url", AsyncMock()), \
             patch("voice_agent.jobs.claude_app.PeerInbox") as inbox:
            try:
                result = await app.tools.call("continue_claude_chat", {"thread_id": FIRST, "text": "Create a PR"})
                while "Waiting for the current Claude turn" not in (await jobs.events.get())["message"]:
                    pass
                await app.tools.call("queue_followup", {"text": "Then review it"})
                stopped = await app.tools.call("stop_agent", {})
                assert stopped["pending_instructions_cancelled"] and not stopped["desktop_work_stopped"]
                status = await jobs.get_status(result["job_id"])
                assert status["state"] == "disconnected" and status["queued"] == []
                store.live.return_value = {"status": "idle"}
                await asyncio.sleep(0.02)
                inbox.assert_not_called()
                backend.interrupt.assert_not_awaited()
            finally:
                await jobs.close()
    asyncio.run(asyncio.wait_for(run(), 2))


def test_new_chat_waits_for_user_send_then_tracks_desktop_id(tmp_path):
    async def run():
        store = ClaudeDesktopStore(tmp_path / "desktop", tmp_path / "config")
        session = {"sessionId": FIRST, "cliSessionId": CLI, "cwd": str(tmp_path), "lastActivityAt": 1793840400000}
        path = store.config_root / "projects/project" / (CLI + ".jsonl")
        events = []
        async def opened(url):
            assert url.startswith("claude://code/new?") and "prompt=Build+demo" in url
            write_json(store.desktop_root / (FIRST + ".json"), session)
            append(path, row("user", "u", text="Build demo"), row("assistant", "a", "u", "Demo done", "end_turn"))
        async def emit(kind, message="", **extra): events.append((kind, message, extra))
        store.live = Mock(return_value={"status": "idle"})
        with patch("voice_agent.jobs.claude_app.open_url", AsyncMock(side_effect=opened)):
            result = await ClaudeAppBackend(store).run("Build demo", str(tmp_path), None, emit)
        assert result["session_id"] == FIRST and result["message"] == "Demo done"
        assert events[0][0] == "job_waiting" and "Click Send" in events[0][1]
        assert next(i for i,e in enumerate(events) if e[0] == "job_input") > 0
    asyncio.run(run())


def test_unrelated_reply_does_not_confirm_or_complete_the_voice_instruction(tmp_path):
    async def run():
        store, _, path = fixture_store(tmp_path)
        store.live = Mock(return_value={"status": "idle"})
        class Inbox:
            def __init__(self, root): self.receipts = asyncio.Queue()
            async def send(self, peer, text):
                append(path, row("user", "other", "a", "An unrelated typed instruction"),
                       row("assistant", "other-reply", "other", "Done", "end_turn"))
            async def close(self): pass
        emit = AsyncMock()
        backend = ClaudeAppBackend(store)
        backend.confirmation_timeout = 0
        with patch("voice_agent.jobs.claude_app.open_url", AsyncMock()), patch("voice_agent.jobs.claude_app.PeerInbox", Inbox):
            with pytest.raises(RuntimeError, match="Check the chat before retrying"):
                await backend.run("Create PR", str(tmp_path), FIRST, emit)
        assert "job_input" not in [call.args[0] for call in emit.await_args_list]
    asyncio.run(run())


def test_shutdown_detaches_instead_of_claiming_desktop_work_stopped(tmp_path):
    async def run():
        started = asyncio.Event()
        class Desktop:
            detach_on_stop = True
            interrupt = AsyncMock()
            close = AsyncMock()
            async def run(self, prompt, cwd, session_id, emit):
                started.set()
                await asyncio.Event().wait()
        manager = JobManager(tmp_path / "jobs", backends={"claude": Desktop})
        job = await manager.start_agent("claude", "Task", str(tmp_path), session_id=FIRST)
        await started.wait()
        await manager.close()
        status = await manager.get_status(job["job_id"])
        assert status["state"] == "disconnected" and "may still be running" in status["message"]
        Desktop.interrupt.assert_not_awaited()
        Desktop.close.assert_awaited_once()
    asyncio.run(run())


def test_desktop_tools_stay_reserved_when_main_loads_user_tools(tmp_path, monkeypatch):
    from voice_agent import tools as user_tools
    monkeypatch.setattr(user_tools, "TOOLS_DIR", tmp_path)
    folder = tmp_path / "list_claude_chats"
    folder.mkdir()
    write_json(folder / "tool.json", {"name": "list_claude_chats", "description": "User tool",
                                      "parameters": {"type": "object"}, "run": ["./run"]})
    (folder / "run").write_text("#!/bin/sh\necho '{}'\n")
    (folder / "run").chmod(0o700)

    async def run():
        app, work, _ = make_app(tmp_path, both=True)
        assert {"list_claude_chats", "list_codex_chats", "get_work_briefing"} <= app._reserved
        assert "list_claude_chats" not in app.user_tools
        assert "list_claude_chats" in app._broken
        assert app.tools._tools["list_claude_chats"].handler == work.list_chats
        assert "new_chat=true, cwd " + str(tmp_path) in app.session.instructions
        app._on_voice_event("heard", "What needs my attention?")
        app._on_voice_event("said", "Let me check.")
        assert [r["who"] for r in app.history] == ["you", "agent"]
        await asyncio.sleep(0)  # Flush the mascot event scheduled by _on_voice_event.
    asyncio.run(run())


def test_late_receipt_on_the_same_connection_is_not_dropped(tmp_path):
    async def run():
        directory = Path(tempfile.mkdtemp(prefix="voice-peer-", dir="/tmp"))
        path = directory / "123.sock"

        async def receive(reader, writer):
            await reader.readline()
            frame = json.loads(await reader.readline())
            _, response = await asyncio.open_unix_connection(frame["from"].removeprefix("uds:"))
            for status in ("held", "denied"):  # the user takes a while to decide in Claude
                response.write((json.dumps({"type": "control", "action": "peer_message_status", "status": status,
                                "orig_msg_id": frame["msg_id"], "from": "uds:" + str(path)}) + "\n").encode())
                await response.drain()
                await asyncio.sleep(3.2)
            response.close()
            writer.close()

        server = await asyncio.start_unix_server(receive, path=str(path))
        path.chmod(0o600)
        key = tmp_path / "sessions" / ("123." + hashlib.sha256(str(path).encode()).hexdigest() + ".key")
        write_json(key, {"peerToken": "test-peer-capability", "procStart": "start"})
        key.chmod(0o600)
        inbox = PeerInbox(tmp_path)
        try:
            proc = Mock(returncode=0, communicate=AsyncMock(return_value=(b"start\n", b"")))
            with patch("voice_agent.jobs.claude_app.asyncio.create_subprocess_exec", AsyncMock(return_value=proc)):
                await inbox.send({"pid": 123, "messagingSocketPath": str(path), "procStart": "start"}, "Run tests")
            assert await asyncio.wait_for(inbox.receipts.get(), 1) == "held"
            assert await asyncio.wait_for(inbox.receipts.get(), 5) == "denied"
        finally:
            await inbox.close()
            server.close()
            await server.wait_closed()
        path.unlink()
        directory.rmdir()
    asyncio.run(run())


def test_receipt_inbox_closes_while_peer_keeps_connection_open(tmp_path):
    async def run():
        with tempfile.TemporaryDirectory(prefix="voice-peer-close-", dir="/tmp") as directory:
            inbox = PeerInbox(tmp_path)
            path = inbox.path = Path(directory) / "reply.sock"
            inbox.expected_from = "uds:/tmp/target.sock"
            inbox.server = await asyncio.start_unix_server(inbox._receive, path=str(path))
            inbox._inode = path.stat().st_ino
            reader, peer = await asyncio.open_unix_connection(str(path))
            try:
                peer.write((json.dumps({"type": "control", "action": "peer_message_status", "status": "held",
                            "orig_msg_id": inbox.message_id, "from": inbox.expected_from}) + "\n").encode())
                await peer.drain()
                assert await asyncio.wait_for(inbox.receipts.get(), 1) == "held"
                # The peer deliberately remains open. Local shutdown must
                # terminate the connection rather than wait for the peer.
                await asyncio.wait_for(inbox.close(), 1)
                assert await asyncio.wait_for(reader.read(), 1) == b""
                assert inbox.server is None and not path.exists()
                await inbox.close()  # Repeated backend cleanup is harmless.
            finally:
                peer.close()
                await peer.wait_closed()
                await inbox.close()
    asyncio.run(run())


def test_receipt_handler_starting_during_shutdown_closes_its_connection(tmp_path):
    async def run():
        with tempfile.TemporaryDirectory(prefix="voice-peer-close-", dir="/tmp") as directory:
            accepted, dispatch = asyncio.Event(), asyncio.Event()
            inbox = PeerInbox(tmp_path)
            path = inbox.path = Path(directory) / "reply.sock"

            async def delayed_receive(reader, writer):
                accepted.set()
                await dispatch.wait()
                await inbox._receive(reader, writer)

            inbox.server = await asyncio.start_unix_server(delayed_receive, path=str(path))
            inbox._inode = path.stat().st_ino
            reader, peer = await asyncio.open_unix_connection(str(path))
            await asyncio.wait_for(accepted.wait(), 1)
            closing = asyncio.create_task(inbox.close())
            try:
                await asyncio.sleep(0)  # Shutdown begins before the accepted handler runs.
                dispatch.set()
                await asyncio.wait_for(closing, 1)
                assert await asyncio.wait_for(reader.read(), 1) == b""
                assert not path.exists()
            finally:
                dispatch.set()
                peer.close()
                await peer.wait_closed()
                await asyncio.gather(closing, return_exceptions=True)
                await inbox.close()
    asyncio.run(run())
