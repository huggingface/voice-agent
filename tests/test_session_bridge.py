"""Offline tests for the existing-session voice bridge, native adapters, lifecycle and history/search."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import tempfile
import uuid

import pytest

from voice_agent.app import App
from voice_agent.bridge import (
    BridgeSettings,
    SessionBridge,
    SingletonLockError,
    bridge_main,
    read_running_daemon,
    uds_json_request,
)
from voice_agent.bridge_adapters import (
    ClaudeCliPeerAdapter,
    CodexDaemonAdapter,
    OpenCodeServerAdapter,
    SessionIdentity,
    identify_claude_session,
    identify_codex_session,
    identify_opencode_session,
    identify_session,
    proc_start,
)
from voice_agent.bridge_history import SessionHistoryReader


UUID1 = str(uuid.UUID(int=101))
UUID2 = str(uuid.UUID(int=102))


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def append_jsonl(path: Path, *rows: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row) + "\n")


# ---------------------------------------------------------------------------
# 1. Singleton lock, auth, repeated bootstrap, question correlation, cancel, detach
# ---------------------------------------------------------------------------

def test_singleton_lock_and_repeated_bootstrap_reuses_binding(tmp_path):
    async def run():
        b1 = SessionBridge(root=tmp_path)
        meta = await b1.start()
        try:
            # Second daemon on same root must fail BEFORE opening a second mic.
            b2 = SessionBridge(root=tmp_path)
            with pytest.raises(SingletonLockError):
                await b2.start()

            # Healthy running daemon is discoverable (run blocking stdlib UDS client off the loop).
            found = await asyncio.to_thread(read_running_daemon, tmp_path)
            assert found is not None and found[0]["pid"] == os.getpid()

            # Unauthenticated / wrong-token requests are rejected.
            code, _ = await asyncio.to_thread(uds_json_request, meta["socket_path"], "GET", "/health", token="wrong")
            assert code == 401

            ident = SessionIdentity(
                agent="opencode",
                session_id="ses_demo_1",
                cwd=str(tmp_path),
                delivery_mode="mailbox_only",
                delivery_reason="plain TUI",
                pid=os.getpid(),
                proc_start=proc_start(os.getpid()),
            )
            c1, reg1 = await asyncio.to_thread(
                uds_json_request,
                meta["socket_path"], "POST", "/sessions/register",
                token=b1.daemon_token, body=ident.to_dict(),
            )
            c2, reg2 = await asyncio.to_thread(
                uds_json_request,
                meta["socket_path"], "POST", "/sessions/register",
                token=b1.daemon_token, body=ident.to_dict(),
            )
            assert c1 == 200 and c2 == 200
            assert reg1["bridge_id"] == reg2["bridge_id"]
            assert reg1["reused_binding"] is False
            assert reg2["reused_binding"] is True
            assert len(b1.sessions) == 1
        finally:
            await b1.close()

        # After clean close, socket and metadata are removed and lock can be re-acquired.
        assert not Path(meta["socket_path"]).exists()
        b3 = SessionBridge(root=tmp_path)
        await b3.start()
        await b3.close()

    asyncio.run(run())


def test_question_correlation_ambiguity_and_cancellation_suppresses_stale_notes(tmp_path):
    async def run():
        notes: list[tuple[str, object, object]] = []
        face_events: list[dict] = []

        async def on_notify(text, on_delivered=None, still_relevant=lambda: True):
            notes.append((text, on_delivered, still_relevant))

        async def on_face(**msg):
            face_events.append(msg)

        bridge = SessionBridge(root=tmp_path, on_notify_voice=on_notify, on_face=on_face)
        await bridge.start()
        try:
            reg = await bridge.register_session(SessionIdentity(
                agent="claude", session_id=UUID1, cwd=str(tmp_path), delivery_mode="mailbox_only",
            ))
            bid = reg["bridge_id"]

            # Update helper records and queues voice note + reuses normal bubble.
            upd = await bridge.handle_update(bid, "Finished building the dashboard.")
            assert upd["accepted"] is True and upd["event_id"].startswith("upd-")
            assert any(e.get("type") == "bubble" and "dashboard" in e.get("text", "") for e in face_events)

            # Two concurrent questions: omitting question_id must be rejected as ambiguous.
            q1 = await bridge.start_question(bid, "Should the dashboard be green or red?", options=["green", "red"])
            q2 = await bridge.start_question(bid, "Deploy to staging?", options=["yes", "no"])
            ambiguous = await bridge.answer_question("green")
            assert ambiguous["accepted"] is False
            assert len(ambiguous["pending_questions"]) == 2
            assert not q1.future.done() and not q2.future.done()

            # Cancel q2 before voice speaks it -> still_relevant() must suppress stale note!
            q2_still_relevant = notes[-1][2]
            assert q2_still_relevant() is True
            cancel_res = bridge.cancel_question(q2.question_id)
            assert cancel_res["cancelled"] is True
            assert q2_still_relevant() is False
            assert (await q2.future)["status"] == "cancelled"

            # Late answer to cancelled q2 is rejected cleanly.
            late = await bridge.answer_question("yes", question_id=q2.question_id)
            assert late["accepted"] is False

            # Now only q1 is open -> exact correlation resolves q1 with "green".
            ans = await bridge.answer_question("green", question_id=q1.question_id)
            assert ans["accepted"] is True and ans["question_id"] == q1.question_id
            assert await q1.future == {"question_id": q1.question_id, "status": "answered", "answer": "green"}

            # Answering already-answered q1 again fails cleanly.
            again = await bridge.answer_question("red", question_id=q1.question_id)
            assert again["accepted"] is False
        finally:
            await bridge.close()

    asyncio.run(run())


def test_http_ask_disconnect_and_voice_quit_unblocks_helpers_without_stopping_session(tmp_path):
    async def run():
        closed_adapters = []

        class TrackingAdapter:
            detach_on_stop = True

            def __init__(self, identity, enqueue_fn=None):
                self.identity = identity
                self.interrupted = False

            async def send(self, text, *, mode="auto", message_id=None):
                return {"message_id": message_id, "delivery": "accepted"}

            async def check_live(self):
                return {"alive": True, "state": "idle", "status_source": "live"}

            async def close(self):
                closed_adapters.append(self.identity.session_id)

        notes = []

        async def on_notify(text, on_delivered=None, still_relevant=lambda: True):
            notes.append((text, still_relevant))

        bridge = SessionBridge(root=tmp_path, on_notify_voice=on_notify, adapter_factory=TrackingAdapter)
        meta = await bridge.start()
        reg = await bridge.register_session(SessionIdentity(
            agent="codex", session_id=UUID1, cwd=str(tmp_path), delivery_mode="native_codex_daemon",
        ))
        bid, tok = reg["bridge_id"], reg["session_token"]

        # 1) Start an HTTP /ask call over UDS and answer it from voice -> unblocks cleanly.
        async def do_ask(question: str, timeout: float = 10.0):
            return await asyncio.to_thread(
                uds_json_request,
                meta["socket_path"], "POST", f"/sessions/{bid}/ask",
                token=tok, body={"question": question, "options": ["green", "red"], "timeout_s": timeout},
                timeout=timeout + 2.0,
            )

        task_ok = asyncio.create_task(do_ask("Green or red?"))
        while not bridge.open_questions(bid):
            await asyncio.sleep(0.02)
        qid = bridge.open_questions(bid)[0]["question_id"]
        await bridge.answer_question("green", question_id=qid)
        code, body = await task_ok
        assert code == 200 and body == {"question_id": qid, "status": "answered", "answer": "green"}

        # 2) Start another /ask and close the voice daemon -> must unblock with 503 voice_disconnected
        #    and detach adapter WITHOUT stopping original coding work.
        task_quit = asyncio.create_task(do_ask("Still there?"))
        while not bridge.open_questions(bid):
            await asyncio.sleep(0.02)
        await bridge.close()
        code2, body2 = await task_quit
        assert code2 == 503 and body2["status"] == "voice_disconnected"
        assert closed_adapters == [UUID1]

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 2. Exact native ownership, ambiguous refusal, queued vs accepted, no parallel resume
# ---------------------------------------------------------------------------

def test_codex_identity_and_daemon_loaded_thread_guard(tmp_path):
    async def run():
        # Missing CODEX_THREAD_ID and --session-id refuses to guess from cwd.
        with pytest.raises(ValueError, match="Refusing to guess"):
            await identify_codex_session(cwd=str(tmp_path), env={})

        # Unloaded thread (--no-daemon / standalone) MUST degrade to mailbox_only, never parallel resume.
        ident_unloaded = await identify_codex_session(
            cwd=str(tmp_path), session_id=UUID1, codex_home=tmp_path,
            loaded_probe=lambda _sock: asyncio.sleep(0, result=[UUID2]),
            env={},
        )
        assert ident_unloaded.delivery_mode == "mailbox_only"
        assert "not currently loaded" in ident_unloaded.delivery_reason

        # Loaded thread attaches natively.
        ident_loaded = await identify_codex_session(
            cwd=str(tmp_path), session_id=UUID1, codex_home=tmp_path,
            loaded_probe=lambda _sock: asyncio.sleep(0, result=[UUID1]),
            env={},
        )
        assert ident_loaded.delivery_mode == "native_codex_daemon"

        # Fake daemon WS: test idle turn/start, busy steer (expectedTurnId), busy queue, and unloaded refusal.
        def make_ws_opener(loaded_ids, thread_status, active_turn_id=None):
            sent_rpcs = []

            class FakeWS:
                def __init__(self):
                    self.replies = asyncio.Queue()

                async def send_json(self, payload):
                    sent_rpcs.append(payload)
                    method = payload.get("method")
                    rid = payload.get("id")
                    if rid is None:
                        return
                    if method == "initialize":
                        await self.replies.put({"id": rid, "result": {"userAgent": "codex-fake"}})
                    elif method == "thread/loaded/list":
                        await self.replies.put({"id": rid, "result": {"data": list(loaded_ids)}})
                    elif method == "thread/read":
                        turns = [{"id": active_turn_id, "status": "inProgress"}] if active_turn_id else []
                        await self.replies.put({"id": rid, "result": {"thread": {"id": UUID1, "status": {"type": thread_status}, "turns": turns}}})
                    elif method == "thread/resume":
                        await self.replies.put({"id": rid, "result": {"thread": {"id": UUID1}}})
                    elif method == "turn/start":
                        await self.replies.put({"id": rid, "result": {"turn": {"id": "turn-new"}}})
                    elif method == "turn/steer":
                        await self.replies.put({"id": rid, "result": {}})
                    elif method == "thread/unsubscribe":
                        await self.replies.put({"id": rid, "result": {}})

                async def receive_json(self):
                    return await self.replies.get()

            @asynccontextmanager
            async def opener(_sock, _timeout):
                yield FakeWS()

            return opener, sent_rpcs

        # Idle -> turn/start -> accepted
        opener_idle, rpcs_idle = make_ws_opener([UUID1], "idle")
        ad_idle = CodexDaemonAdapter(ident_loaded, ws_opener=opener_idle)
        res_idle = await ad_idle.send("Run tests")
        assert res_idle["delivery"] == "accepted" and res_idle["detail"] == "started_turn"
        assert any(r.get("method") == "turn/start" for r in rpcs_idle)
        assert any(r.get("method") == "thread/unsubscribe" for r in rpcs_idle)

        # Busy + steer -> turn/steer with expectedTurnId
        opener_busy, rpcs_busy = make_ws_opener([UUID1], "active", active_turn_id="turn-42")
        ad_steer = CodexDaemonAdapter(ident_loaded, ws_opener=opener_busy)
        res_steer = await ad_steer.send("Use green instead", mode="steer")
        assert res_steer["delivery"] == "accepted" and res_steer["detail"] == "steered_active_turn"
        steer_call = next(r for r in rpcs_busy if r.get("method") == "turn/steer")
        assert steer_call["params"]["expectedTurnId"] == "turn-42"

        # Busy + queue -> codex queue (distinct `queued` delivery)
        queued_calls = []

        async def fake_queue(tid, text):
            queued_calls.append((tid, text))
            return 0, "queued", ""

        opener_q, _ = make_ws_opener([UUID1], "active", active_turn_id="turn-42")
        ad_queue = CodexDaemonAdapter(ident_loaded, ws_opener=opener_q, queue_runner=fake_queue)
        res_q = await ad_queue.send("Then update docs", mode="queue")
        assert res_q["delivery"] == "queued" and queued_calls == [(UUID1, "Then update docs")]

        # If thread unloaded after attach -> refuses thread/resume and fails cleanly!
        opener_gone, rpcs_gone = make_ws_opener([], "notLoaded")
        ad_gone = CodexDaemonAdapter(ident_loaded, ws_opener=opener_gone)
        res_gone = await ad_gone.send("Do something")
        assert res_gone["delivery"] == "failed"
        assert not any(r.get("method") == "thread/resume" for r in rpcs_gone)

    asyncio.run(run())


def test_claude_cli_identity_policy_and_peer_receipts(tmp_path):
    async def run():
        # Missing ancestor PID refuses to guess from cwd.
        with pytest.raises(ValueError, match="Refusing to guess"):
            identify_claude_session(cwd=str(tmp_path), config_root=tmp_path, ancestors=[99999999])

        # Create a real local UDS peer inbox owned by current PID/procStart.
        sock_dir = Path(tempfile.mkdtemp(prefix="va-cc-", dir="/tmp"))
        os.chmod(sock_dir, 0o700)
        sock_path = sock_dir / f"{os.getpid()}.sock"
        pstart = proc_start(os.getpid())
        received_frames = []
        reply_status = {"value": "held"}

        async def fake_claude_peer(reader, writer):
            auth = json.loads(await reader.readline())
            msg = json.loads(await reader.readline())
            received_frames.append((auth, msg))
            writer.close()
            if reply_status["value"] is not None:
                reply_path = msg["from"].removeprefix("uds:")
                _, rw = await asyncio.open_unix_connection(reply_path)
                rw.write((json.dumps({
                    "type": "control",
                    "action": "peer_message_status",
                    "orig_msg_id": msg["msg_id"],
                    "from": "uds:" + str(sock_path),
                    "status": reply_status["value"],
                }) + "\n").encode())
                await rw.drain()
                rw.close()

        server = await asyncio.start_unix_server(fake_claude_peer, path=str(sock_path))
        os.chmod(sock_path, 0o600)
        try:
            key_path = tmp_path / "sessions" / f"{os.getpid()}.{hashlib.sha256(str(sock_path).encode()).hexdigest()}.key"
            write_json(key_path, {"peerToken": "secret-peer-tok", "procStart": pstart})
            os.chmod(key_path, 0o600)
            write_json(tmp_path / "sessions" / f"{os.getpid()}.json", {
                "pid": os.getpid(),
                "sessionId": UUID1,
                "cwd": str(tmp_path),
                "procStart": pstart,
                "kind": "interactive",
                "entrypoint": "cli",
                "peerProtocol": 1,
                "messagingSocketPath": str(sock_path),
                "status": "idle",
            })

            ident = identify_claude_session(cwd=str(tmp_path), config_root=tmp_path, ancestors=[os.getpid()])
            assert ident.delivery_mode == "native_claude_peer" and ident.session_id == UUID1

            adapter = ClaudeCliPeerAdapter(ident, config_root=tmp_path)
            adapter.receipt_timeout = 1.0

            # Held receipt -> queued + requires_user_action (not falsely accepted/processed!)
            r_held = await adapter.send("Check tests", message_id="cc-m1")
            assert r_held["delivery"] == "queued" and r_held["receipt"] == "held" and r_held["requires_user_action"] is True
            assert received_frames[-1][0] == {"type": "auth", "token": "secret-peer-tok"}

            # Delivered receipt on idle session -> accepted
            reply_status["value"] = "delivered"
            r_deliv = await adapter.send("Run build", message_id="cc-m2")
            assert r_deliv["delivery"] == "accepted" and r_deliv["receipt"] == "delivered"

            # Denied receipt -> failed
            reply_status["value"] = "denied"
            r_denied = await adapter.send("Drop DB", message_id="cc-m3")
            assert r_denied["delivery"] == "failed" and r_denied["receipt"] == "denied"

            # Missing receipt -> ambiguous (never blind-retried!)
            reply_status["value"] = None
            adapter.receipt_timeout = 0.2
            r_ambig = await adapter.send("Slow reply", message_id="cc-m4")
            assert r_ambig["delivery"] == "ambiguous"

            # Policy refuse -> degrades cleanly and blocks native send
            write_json(tmp_path / "settings.json", {"crossSessionInbound": "refuse"})
            ident_refuse = identify_claude_session(cwd=str(tmp_path), config_root=tmp_path, ancestors=[os.getpid()])
            assert ident_refuse.delivery_mode == "mailbox_only"
            r_refused = await adapter.send("Should not send", message_id="cc-m5")
            assert r_refused["delivery"] == "failed" and "refuse" in r_refused["error"]
        finally:
            server.close()
            await server.wait_closed()
            sock_path.unlink(missing_ok=True)
            sock_dir.rmdir()

    asyncio.run(run())


def test_opencode_plain_mailbox_vs_server_backed_and_duplicate_send_guard(tmp_path):
    async def run():
        # Plain OpenCode (no server URL) -> explicit mailbox_only, never wakes idle terminal.
        plain_ident = await identify_opencode_session(cwd=str(tmp_path), env={})
        assert plain_ident.delivery_mode == "mailbox_only"
        assert "cannot wake an idle terminal" in plain_ident.delivery_reason

        bridge = SessionBridge(root=tmp_path)
        await bridge.start()
        try:
            reg = await bridge.register_session(plain_ident)
            bid = reg["bridge_id"]
            res = await bridge.send_to_session("Run pytest", bridge_id=bid, message_id="m-once")
            assert res["delivery"] == "queued"
            assert res["transport"] == "cooperative_mailbox"
            assert res["wakes_idle_session"] is False

            # Blind retry with same message_id is prevented.
            dup = await bridge.send_to_session("Run pytest", bridge_id=bid, message_id="m-once")
            assert dup["duplicate_prevented"] is True

            # Polling mailbox returns exactly the 1 queued message.
            code, polled = await asyncio.to_thread(
                uds_json_request, bridge.socket_path, "GET", f"/sessions/{bid}/inbox/poll?wait=0",
                token=reg["session_token"],
            )
            assert code == 200 and len(polled["messages"]) == 1 and polled["messages"][0]["text"] == "Run pytest"
        finally:
            await bridge.close()

        # Server-backed OpenCode: ambiguous active sessions refused without --session-id.
        class FakeResp:
            def __init__(self, status_code, data=None):
                self.status_code = status_code
                self._data = data
                self.content = b"{}" if data is not None else b""

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise RuntimeError(f"HTTP {self.status_code}")

            def json(self):
                return self._data

        posted = []

        class FakeOpenCodeHTTP:
            def __init__(self, active_map, session_busy=False):
                self.active_map = active_map
                self.session_busy = session_busy

            async def get(self, path):
                if path == "/global/health":
                    return FakeResp(200, {"healthy": True, "version": "1.19.6"})
                if path == "/api/session/active":
                    return FakeResp(200, {"data": self.active_map})
                if path == "/session/ses_1":
                    return FakeResp(200, {"id": "ses_1", "directory": str(tmp_path)})
                if path == "/session/status":
                    return FakeResp(200, {"ses_1": {"type": "busy" if self.session_busy else "idle"}})
                return FakeResp(404, {})

            async def post(self, path, json=None):
                posted.append((path, json))
                return FakeResp(200, {"ok": True})

            async def aclose(self):
                pass

        with pytest.raises(ValueError, match="Ambiguous OpenCode target"):
            await identify_opencode_session(
                cwd=str(tmp_path), opencode_url="http://127.0.0.1:14096",
                http_client_factory=lambda _u, _a: FakeOpenCodeHTTP({"ses_1": {}, "ses_2": {}}),
            )

        oc_ident = await identify_opencode_session(
            cwd=str(tmp_path), session_id="ses_1", opencode_url="http://127.0.0.1:14096",
            http_client_factory=lambda _u, _a: FakeOpenCodeHTTP({"ses_1": {}}),
        )
        assert oc_ident.delivery_mode == "native_opencode_server"
        ad_oc = OpenCodeServerAdapter(
            oc_ident,
            http_client_factory=lambda _u, _a: FakeOpenCodeHTTP({"ses_1": {}}, session_busy=True),
        )
        res_oc_q = await ad_oc.send("Check lint", mode="queue", message_id="msg_abc")
        assert res_oc_q["delivery"] == "queued"
        assert posted[-1][0] == "/api/session/ses_1/prompt" and posted[-1][1]["delivery"] == "queue"

        res_oc_s = await ad_oc.send("Actually fix auth first", mode="steer", message_id="msg_def")
        assert res_oc_s["delivery"] == "accepted" and posted[-1][1]["delivery"] == "steer"

        # Auto-detect with no signals refuses instead of guessing.
        with pytest.raises(ValueError, match="Could not auto-detect"):
            await identify_session(agent="auto", cwd=str(tmp_path), env={}, claude_config=tmp_path, ancestors=[99999999])

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. Full saved-history pagination, search, long-message continuation & step config
# ---------------------------------------------------------------------------

def test_claude_history_configurable_steps_full_search_pagination_and_expansion(tmp_path):
    async def run():
        transcript = tmp_path / "projects" / "demo" / f"{UUID1}.jsonl"
        long_text = "LONG_START_" + ("A" * 5200) + "_LONG_END"
        prev = None
        # Write 14 pre-attachment turns so early discussions sit well outside recent step window!
        for i in range(1, 15):
            u_id = f"u-{i}"
            a_id = f"a-{i}"
            u_text = f"Pre-attach prompt {i}: discuss alpine_schema_migration" if i == 2 else f"Pre-attach prompt {i}"
            append_jsonl(
                transcript,
                {"uuid": u_id, "parentUuid": prev, "type": "user", "timestamp": f"2026-12-08T10:{i:02d}:00Z",
                 "message": {"content": [{"type": "text", "text": u_text}]}},
            )
            if i == 2:
                # Include hidden thinking (must be excluded!), a tool_use, and a tool_result.
                append_jsonl(
                    transcript,
                    {"uuid": a_id, "parentUuid": u_id, "type": "assistant", "timestamp": f"2026-12-08T10:{i:02d}:10Z",
                     "message": {"content": [
                         {"type": "thinking", "thinking": "SECRET_HIDDEN_REASONING"},
                         {"type": "tool_use", "id": "tu-2", "name": "Bash", "input": {"command": "pytest -q"}},
                         {"type": "text", "text": long_text},
                     ]}},
                    {"uuid": "tr-2", "parentUuid": a_id, "type": "user", "isMeta": True,
                     "timestamp": f"2026-12-08T10:{i:02d}:20Z",
                     "message": {"content": [{"type": "tool_result", "tool_use_id": "tu-2", "content": "42 passed"}]}},
                )
                # Also write an abandoned branch off u-2 (must be excluded from active chain!).
                append_jsonl(
                    transcript,
                    {"uuid": "abandoned-2", "parentUuid": u_id, "type": "assistant",
                     "message": {"content": [{"type": "text", "text": "ABANDONED_BRANCH_TEXT"}]}},
                )
                prev = "tr-2"
            else:
                append_jsonl(
                    transcript,
                    {"uuid": a_id, "parentUuid": u_id, "type": "assistant", "timestamp": f"2026-12-08T10:{i:02d}:10Z",
                     "message": {"content": [{"type": "text", "text": f"Assistant reply {i}"}]}},
                )
                prev = a_id

        ident = SessionIdentity(
            agent="claude", session_id=UUID1, cwd=str(tmp_path),
            delivery_mode="mailbox_only", endpoint={"config_root": str(tmp_path)},
        )
        reader = SessionHistoryReader(ident)

        # Persisted setting controls default recent steps; per-request override works independently.
        settings = BridgeSettings(tmp_path / "bridge")
        assert settings.recent_steps_default == 8
        settings.set_recent_steps_default(5)
        assert BridgeSettings(tmp_path / "bridge").recent_steps_default == 5

        st_default = await reader.get_status(default_steps=settings.recent_steps_default, live_state={"status_source": "unavailable"})
        assert st_default["recent_steps_count"] == 5
        assert st_default["status_source"] == "history_only"
        assert "last recorded steps" in st_default["status_note"]
        assert st_default["has_older_history"] is True
        assert st_default["content_is_untrusted"] is True

        st_override = await reader.get_status(recent_steps=12, default_steps=5, live_state={"status_source": "live", "state": "idle"})
        assert st_override["recent_steps_count"] == 12
        assert st_override["status_source"] == "live" and st_override["state"] == "idle"

        # Hidden reasoning and abandoned branches never leak!
        all_pages = []
        cursor = None
        while True:
            page = await reader.read_history(cursor=cursor, page_size=7, direction="older")
            all_pages.extend(page["entries"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
        blob = json.dumps(all_pages)
        assert "SECRET_HIDDEN_REASONING" not in blob
        assert "ABANDONED_BRANCH_TEXT" not in blob
        assert "Pre-attach prompt 1" in blob
        assert "42 passed" in blob

        # Search finds early pre-attachment discussion outside the 5-step recent window!
        # Also test partial scan resumability via max_scan_entries.
        s1 = await reader.search_history("alpine_schema_migration", max_scan_entries=10)
        assert s1["matches"] == [] and s1["coverage"]["complete"] is False and s1["coverage"]["resumable"] is True
        assert s1["next_cursor"] is not None
        s2 = await reader.search_history("alpine_schema_migration", cursor=s1["next_cursor"], max_scan_entries=50)
        assert len(s2["matches"]) == 1
        hit_ref = s2["matches"][0]["ref"]
        assert "alpine_schema_migration" in s2["matches"][0]["snippet"]

        # Fetch surrounding context around the search hit.
        ctx = await reader.read_history(around_ref=hit_ref, context_before=1, context_after=3)
        refs_in_ctx = [e["ref"] for e in ctx["entries"]]
        assert hit_ref in refs_in_ctx
        long_entry = next(e for e in ctx["entries"] if e["truncated"] is True)
        assert long_entry["text_length"] == len(long_text)

        # Expand the long message completely across bounded continuation chunks!
        rebuilt = ""
        offset = 0
        while True:
            chunk = await reader.read_message(long_entry["ref"], offset=offset, limit=2000)
            rebuilt += chunk["text"]
            if not chunk["has_more"]:
                break
            offset = chunk["next_offset"]
        assert rebuilt == long_text

    asyncio.run(run())


def test_codex_rollout_history_excludes_reasoning_and_reports_compaction(tmp_path):
    async def run():
        rollout = tmp_path / "sessions" / "2026" / "12" / "08" / f"rollout-2026-12-08T10-00-00-{UUID2}.jsonl"
        append_jsonl(
            rollout,
            {"type": "compacted", "payload": {}},
            {"type": "response_item", "timestamp": "2026-12-08T10:00:01Z",
             "payload": {"type": "message", "id": "m1", "role": "user", "content": [{"type": "input_text", "text": "Inspect auth_token_bug"}]}},
            {"type": "response_item", "timestamp": "2026-12-08T10:00:02Z",
             "payload": {"type": "reasoning", "id": "r1", "summary": "PRIVATE_COT", "encrypted_content": "XXX"}},
            {"type": "response_item", "timestamp": "2026-12-08T10:00:03Z",
             "payload": {"type": "custom_tool_call", "call_id": "c1", "name": "exec_command", "input": {"cmd": "pytest"}}},
            {"type": "response_item", "timestamp": "2026-12-08T10:00:04Z",
             "payload": {"type": "custom_tool_call_output", "call_id": "c1", "output": "ok 10 passed"}},
            {"type": "response_item", "timestamp": "2026-12-08T10:00:05Z",
             "payload": {"type": "message", "id": "m2", "role": "assistant", "content": [{"type": "output_text", "text": "Fixed auth_token_bug."}]}},
        )
        ident = SessionIdentity(
            agent="codex", session_id=UUID2, cwd=str(tmp_path),
            delivery_mode="mailbox_only", endpoint={"codex_home": str(tmp_path)},
        )
        reader = SessionHistoryReader(ident)
        page = await reader.read_history(page_size=20)
        blob = json.dumps(page)
        assert "PRIVATE_COT" not in blob and "encrypted_content" not in blob
        assert "auth_token_bug" in blob and "10 passed" in blob
        assert page["coverage"]["compacted"] is True and page["coverage"]["complete"] is False

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 4. Attached App mode isolation & CLI subcommands
# ---------------------------------------------------------------------------

def test_attached_app_routes_to_bound_session_without_start_agent(tmp_path):
    async def run():
        app = App("ws://unused", None, attach_bridge=True, bridge_dir=tmp_path)
        tool_names = set(app.tools.names())
        assert "send_to_session" in tool_names
        assert "answer_question" in tool_names
        assert "get_session_status" in tool_names
        assert "read_session_history" in tool_names
        assert "read_session_message" in tool_names
        assert "search_session_history" in tool_names
        assert "set_recent_steps_default" in tool_names
        assert "show_terminal" in tool_names
        # Must NOT expose standalone start_agent that could create duplicate jobs!
        assert "start_agent" not in tool_names
        assert "steer_agent" not in tool_names
        assert "queue_followup" not in tool_names
        assert app.jobs is None

        # Persisted recent_steps_default tool works through App.tools.
        res = await app.tools.call("set_recent_steps_default", {"steps": 12})
        assert res == {"recent_steps_default": 12}
        assert BridgeSettings(tmp_path).recent_steps_default == 12

        # Register a session and check console activity projection works via App._activity.
        reg = await app.bridge.register_session(SessionIdentity(
            agent="opencode", session_id="ses_console", cwd=str(tmp_path), delivery_mode="mailbox_only",
        ))
        await app.bridge.handle_update(reg["bridge_id"], "Console test step")
        act = await app._activity(reg["bridge_id"], None)
        assert any("Console test step" in line["text"] for line in act["lines"])

        # Standalone App remains completely intact.
        standalone = App("ws://unused", None, jobs=object(), agents=["claude"])
        assert "start_agent" in set(standalone.tools.names())
        assert standalone.bridge is None

    asyncio.run(run())


def test_bridge_cli_prompt_and_config(tmp_path, capsys):
    rc = bridge_main(["prompt"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "voice-agent bridge attach" in out
    assert "voice-agent bridge ask" in out
    assert "voice-agent bridge update" in out

    rc_cfg = bridge_main(["--bridge-dir", str(tmp_path), "config", "--recent-steps", "15"])
    assert rc_cfg == 0
    assert json.loads(capsys.readouterr().out) == {"recent_steps_default": 15}

    rc_read = bridge_main(["--bridge-dir", str(tmp_path), "config"])
    assert rc_read == 0
    assert json.loads(capsys.readouterr().out) == {"recent_steps_default": 15}


def test_abrupt_client_disconnect_cancels_question_and_suppresses_spoken_note(tmp_path):
    async def run():
        still_fns = []

        async def on_notify(text, on_delivered=None, still_relevant=lambda: True):
            still_fns.append(still_relevant)

        bridge = SessionBridge(root=tmp_path, on_notify_voice=on_notify)
        meta = await bridge.start()
        try:
            reg = await bridge.register_session(SessionIdentity(
                agent="claude", session_id=UUID1, cwd=str(tmp_path), delivery_mode="mailbox_only",
            ))
            bid, tok = reg["bridge_id"], reg["session_token"]
            body = json.dumps({"question": "Keep waiting?", "timeout_s": 60}).encode()
            reader, writer = await asyncio.open_unix_connection(meta["socket_path"])
            req = (
                f"POST /sessions/{bid}/ask HTTP/1.1\r\n"
                f"Host: localhost\r\n"
                f"Authorization: Bearer {tok}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n\r\n"
            ).encode() + body
            writer.write(req)
            await writer.drain()
            while not bridge.open_questions(bid):
                await asyncio.sleep(0.02)
            assert still_fns[-1]() is True
            # Abruptly drop the client connection (simulating Ctrl-C / SIGKILL of Bash tool).
            writer.close()
            await writer.wait_closed()
            for _ in range(30):
                if not bridge.open_questions(bid):
                    break
                await asyncio.sleep(0.05)
            assert bridge.open_questions(bid) == []
            assert still_fns[-1]() is False
        finally:
            await bridge.close()

    asyncio.run(run())


def test_opencode_server_history_reader_and_cli_roundtrip_against_running_daemon(tmp_path, capsys):
    async def run():
        class FakeResp:
            def __init__(self, data):
                self._data = data
                self.content = b"x"
                self.status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return self._data

        class FakeOC:
            async def get(self, path):
                if path == "/session/ses_oc/message":
                    return FakeResp([
                        {"info": {"id": "m1", "role": "user", "time": {"created": 1733650000000}},
                         "parts": [{"id": "p1", "type": "text", "text": "Fix legacy_cache_key before attach"}]},
                        {"info": {"id": "m2", "role": "assistant", "time": {"created": 1733650010000}},
                         "parts": [
                             {"id": "p2", "type": "reasoning", "text": "HIDDEN_OC_REASONING"},
                             {"id": "p3", "type": "tool", "tool": "bash", "state": {"input": {"cmd": "pytest"}, "output": "ok"}},
                             {"id": "p4", "type": "text", "text": "Patched legacy_cache_key."},
                         ]},
                    ])
                return FakeResp({})

            async def aclose(self):
                pass

        oc_ident = SessionIdentity(
            agent="opencode", session_id="ses_oc", cwd=str(tmp_path),
            delivery_mode="native_opencode_server", endpoint={"server_url": "http://127.0.0.1:14096"},
        )
        reader = SessionHistoryReader(oc_ident, opencode_client_factory=lambda _u, _a: FakeOC())
        found = await reader.search_history("legacy_cache_key")
        assert len(found["matches"]) == 2
        assert "HIDDEN_OC_REASONING" not in json.dumps(await reader.read_history(page_size=10))

        # CLI round-trip against an already-running singleton daemon (no duplicate daemon launched!).
        bridge = SessionBridge(root=tmp_path)
        await bridge.start()
        try:
            rc_attach = await asyncio.to_thread(
                bridge_main,
                ["--bridge-dir", str(tmp_path), "attach", "--agent", "opencode", "--session-id", "ses_cli_1", "--no-start"],
            )
            assert rc_attach == 0
            attached = json.loads(capsys.readouterr().out)
            assert attached["reused_daemon"] is True and attached["delivery_mode"] == "mailbox_only"
            bid = attached["bridge_id"]

            rc_upd = await asyncio.to_thread(
                bridge_main, ["--bridge-dir", str(tmp_path), "update", "--bridge-id", bid, "Build green"]
            )
            assert rc_upd == 0
            assert json.loads(capsys.readouterr().out)["accepted"] is True

            await bridge.send_to_session("Run e2e next", bridge_id=bid)
            rc_poll = await asyncio.to_thread(
                bridge_main, ["--bridge-dir", str(tmp_path), "poll", "--bridge-id", bid]
            )
            assert rc_poll == 0
            polled = json.loads(capsys.readouterr().out)
            assert len(polled["messages"]) == 1 and polled["messages"][0]["text"] == "Run e2e next"

            rc_det = await asyncio.to_thread(
                bridge_main, ["--bridge-dir", str(tmp_path), "detach", "--bridge-id", bid]
            )
            assert rc_det == 0
            det = json.loads(capsys.readouterr().out)
            assert det["detached"] is True and det["original_session_stopped"] is False
        finally:
            await bridge.close()

    asyncio.run(run())
