"""Experimental Claude Desktop Code bridge, using its native peer inbox.

Never resumes a desktop session in a parallel CLI process. Peer messages retain
Claude's own approval policy. New-chat URLs prefill only: the user presses Send.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
from pathlib import Path
import stat
import time
from urllib.parse import quote, urlencode
import uuid

from .backends import _public_text


async def open_url(url):
    process = await asyncio.create_subprocess_exec("open", url)
    if await process.wait():
        raise RuntimeError("Could not open Claude Desktop")


class PeerInbox:
    """One authenticated peer send and a bounded, correlated receipt inbox."""

    def __init__(self, config_root):
        self.config_root = Path(config_root)
        self.server = self.path = None
        self.receipts = asyncio.Queue()
        self.message_id = "cc-msg-" + uuid.uuid4().hex
        self.clients = set()
        self._closing = False

    async def send(self, peer, text, priority="next"):
        socket = Path(peer["messagingSocketPath"])
        directory = socket.parent
        # macOS /tmp itself is a standard symlink. Validate the resolved inbox
        # directory/socket, without changing any existing permissions.
        info, parent = socket.lstat(), directory.stat()
        if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                or parent.st_uid != os.getuid() or parent.st_mode & 0o077 or directory.is_symlink()):
            raise RuntimeError("Claude's peer inbox permissions are unsupported")
        process = await asyncio.create_subprocess_exec("ps", "-o", "lstart=", "-p", str(peer["pid"]),
                         stdout=asyncio.subprocess.PIPE, env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
        output, _ = await process.communicate()
        if process.returncode or output.decode().strip() != peer.get("procStart"):
            raise RuntimeError("Claude's session process changed; select the chat again")
        # Current builds hash the advertised path; older builds canonicalized it.
        key_paths = [self.config_root / "sessions" / f"{peer['pid']}.{hashlib.sha256(str(p).encode()).hexdigest()}.key"
                     for p in (socket, socket.resolve())]
        key_path = next((p for p in key_paths if p.exists()), key_paths[0])
        key_info = key_path.lstat()
        if not stat.S_ISREG(key_info.st_mode) or key_info.st_uid != os.getuid() or key_info.st_mode & 0o077:
            raise RuntimeError("Claude's peer authentication file is unsupported")
        key = json.loads(key_path.read_text())
        if not key.get("peerToken") or key.get("procStart") != peer.get("procStart"):
            raise RuntimeError("Claude's peer authentication changed; no message was sent")
        self.path = directory / (uuid.uuid4().hex[:16] + ".sock")
        self.expected_from = "uds:" + quote(str(socket), safe=":/.-_")
        self.server = await asyncio.start_unix_server(self._receive, path=str(self.path), limit=65536)
        os.chmod(self.path, 0o600)
        self._inode = self.path.stat().st_ino
        address = "uds:" + quote(str(self.path), safe=":/.-_")
        content = (f'<cross-session-message from="{address}" from-name="Voice agent" from-mode="default">\n'
                   f'{text}\n</cross-session-message>')
        _, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(socket)), 3)
        try:
            # Authentication as a peer is mandatory even on platforms that
            # accept unauthenticated child frames. Never impersonate a child.
            frames = [{"type": "auth", "token": key["peerToken"]},
                      {"type": "user", "message": {"role": "user", "content": content},
                       "from": address, "priority": priority, "msgV": 1, "msg_id": self.message_id}]
            writer.write(b"".join((json.dumps(f, ensure_ascii=False) + "\n").encode() for f in frames))
            await asyncio.wait_for(writer.drain(), 3)
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
        return content

    async def _receive(self, reader, writer):
        self.clients.add(writer)
        try:
            if self._closing:
                return  # An accepted connection's handler may start during shutdown.
            # No time limit: a "held" receipt can be followed on the same connection, minutes later, by
            # "delivered" or "denied". close() ends the connection when the job is done.
            while line := await reader.readline():
                frame = json.loads(line)
                if (frame.get("type") == "control" and frame.get("action") == "peer_message_status"
                        and frame.get("orig_msg_id") == self.message_id and frame.get("from") == self.expected_from
                        and frame.get("status") in {"held", "delivered", "denied", "expired"}):
                    await self.receipts.put(frame["status"])
        except (OSError, ValueError):
            pass
        finally:
            self.clients.discard(writer)
            writer.close()

    async def close(self):
        self._closing = True
        if self.server:
            self.server.close()
        clients = list(self.clients)
        for writer in clients:
            writer.close()
        # wait_closed() can wait for every active connection. Close those
        # connections first, including peers holding a receipt stream open.
        await asyncio.gather(*(writer.wait_closed() for writer in clients), return_exceptions=True)
        if self.server:
            await self.server.wait_closed()
            self.server = None
        if self.path:
            with contextlib.suppress(FileNotFoundError):
                if self.path.lstat().st_ino == getattr(self, "_inode", None):
                    self.path.unlink()
            self.path = None


class ClaudeAppBackend:
    detach_on_stop = True  # Voice owns monitoring, not the desktop process/turn.
    poll_seconds = 0.5
    confirmation_timeout = 60
    approval_timeout = 600  # a message held for approval in Claude; a lost receipt must not wait forever
    new_chat_timeout = 600

    def __init__(self, store=None):
        from ..claude_context import ClaudeDesktopStore
        self.store = store or ClaudeDesktopStore()
        self.inbox = None
        self.session = None

    async def _new_chat(self, prompt, cwd, emit):
        from ..claude_context import public_input
        before = {s["sessionId"] for s in await asyncio.to_thread(self.store.sessions)}
        # This desktop version caps URL prompts at 14,336 UTF-16 code units.
        # Refuse rather than silently truncate a user's task.
        if len(prompt.encode("utf-16-le")) // 2 > 14336:
            raise ValueError("This task is too long for Claude's new-chat link; create a chat in Claude first")
        await open_url("claude://code/new?" + urlencode({"folder": cwd, "prompt": prompt}))
        request_id = "claude-new-chat"
        await emit("job_waiting", "Your task is ready in Claude Code. Click Send there to start it.",
                   request={"id": request_id, "method": "desktop_send"})
        async with asyncio.timeout(self.new_chat_timeout):
            while True:
                matches = []
                for s in await asyncio.to_thread(self.store.sessions):
                    if s["sessionId"] in before or s.get("isArchived"):
                        continue
                    origin = s.get("originCwd") or s.get("cwd")
                    if not origin or Path(origin).resolve() != Path(cwd).resolve():
                        continue
                    records = await asyncio.to_thread(self.store.records, s)
                    first = next((public_input(r) for r in records if public_input(r)), None)
                    if first == prompt:
                        matches.append(s)
                if len(matches) > 1:
                    raise RuntimeError("Several matching Claude chats were created; select the intended chat explicitly")
                if matches:
                    await emit("job_requests_resolved", "Claude Code started", request_ids=[request_id])
                    return matches[0]
                await asyncio.sleep(self.poll_seconds)

    async def run(self, prompt, cwd, session_id, emit):
        from ..claude_context import public_input
        try:
            if session_id:
                session = await asyncio.to_thread(self.store.get, session_id)
                if session.get("isArchived"):
                    raise ValueError("Unarchive this chat in Claude before continuing it")
                await open_url("claude://code/continue?" + urlencode({"session": session_id}))
                try:
                    async with asyncio.timeout(30):
                        while not (peer := await asyncio.to_thread(self.store.live, session)):
                            session = await asyncio.to_thread(self.store.get, session_id)
                            await asyncio.sleep(self.poll_seconds)
                except TimeoutError as exc:
                    raise RuntimeError("This Claude desktop chat has no supported live inbox. Open it in Claude Code and try again; no message was sent") from exc
                if peer.get("status") == "busy":
                    await emit("job_progress", "Waiting for the current Claude turn; your instruction is queued in this chat",
                               session_id=session_id)
                while peer.get("status") == "busy":
                    await asyncio.sleep(self.poll_seconds)
                    peer = await asyncio.to_thread(self.store.live, session)
                    if not peer:
                        raise RuntimeError("The Claude chat disconnected; your queued instruction was not sent")
                if peer.get("status") != "idle":
                    raise RuntimeError("Claude's current status is unknown; your instruction was not sent")
                path = self.store.transcript(session)
                if path is None:
                    raise RuntimeError("The selected Claude transcript is unavailable; no message was sent")
                offset = path.stat().st_size
                marker = "voice-request-" + uuid.uuid4().hex
                self.inbox = PeerInbox(self.store.config_root)
                await self.inbox.send(peer, f"Voice request {marker}:\n{prompt}")
                await emit("job_progress", "Submitted to the selected Claude chat; waiting for confirmation",
                           session_id=session_id)
                accepted = False
            else:
                try:
                    session = await self._new_chat(prompt, cwd, emit)
                except TimeoutError as exc:
                    raise RuntimeError("Timed out waiting for Send in Claude Code. Check the app before starting this task again") from exc
                path, offset, marker, accepted = self.store.transcript(session), 0, None, False
            self.session = session
            seen_input, final, held = False, "", False
            deadline = time.monotonic() + self.confirmation_timeout
            waiting = False
            while True:
                if self.inbox:
                    while not self.inbox.receipts.empty():
                        status = self.inbox.receipts.get_nowait()
                        if status in {"denied", "expired"}:
                            raise RuntimeError(f"Claude {status} the message; it was not approved. Check the chat before retrying")
                        held = status == "held"
                        if held:
                            held_deadline = time.monotonic() + self.approval_timeout
                            await emit("job_waiting", "Approve the incoming voice message in Claude Code",
                                       request={"id": self.inbox.message_id, "method": "desktop_peer_approval"})
                        else:
                            await emit("job_requests_resolved", "Voice message approved in Claude", request_ids=[self.inbox.message_id])
                            deadline = time.monotonic() + self.confirmation_timeout
                # Incremental reads keep monitoring independent of transcript size.
                records, offset = await asyncio.to_thread(self._appended, path, offset)
                for row in records:
                    user_text = public_input(row)
                    if not seen_input and user_text and (marker in user_text if marker else user_text == prompt):
                        seen_input = accepted = True
                        if held:
                            held = False
                            await emit("job_requests_resolved", "Voice message received in Claude", request_ids=[self.inbox.message_id])
                        await emit("job_input", "")
                        await emit("job_progress", "Claude Code received your instruction", session_id=session["sessionId"])
                    elif seen_input and user_text:
                        if final:
                            return {"state": "completed", "session_id": session["sessionId"], "message": final}
                        raise RuntimeError("Another instruction arrived in Claude before this turn ended; check the chat for its result")
                    if not seen_input or row.get("isSidechain") or row.get("type") != "assistant":
                        continue
                    message = row.get("message") or {}
                    text = _public_text(message.get("content"))
                    if text:
                        await emit("job_trace", text, stream="assistant", entry_id=row.get("uuid"))
                        await emit("job_progress", text)
                    if message.get("stop_reason") == "end_turn":
                        final = text or final
                    if message.get("stop_reason") == "tool_use":
                        final = ""
                    if message.get("stop_reason") in {"max_tokens", "refusal"} or row.get("isApiErrorMessage"):
                        return {"state": "failed", "session_id": session["sessionId"], "message": text or "Claude's turn failed"}
                current = await asyncio.to_thread(self.store.get, session["sessionId"])
                peer = await asyncio.to_thread(self.store.live, current)
                needs_input = bool(current.get("interruptedAwaitingPerson"))
                if needs_input and not waiting:
                    await emit("job_waiting", "Claude Code needs your input in its app",
                               request={"id": "claude-desktop-input", "method": "desktop_input"})
                elif waiting and not needs_input:
                    await emit("job_requests_resolved", "Continuing in Claude Code", request_ids=["claude-desktop-input"])
                waiting = needs_input
                if accepted and final and not needs_input and peer and peer.get("status") == "idle":
                    return {"state": "completed", "session_id": session["sessionId"], "message": final}
                if held and time.monotonic() > held_deadline:
                    raise RuntimeError("The voice message is still waiting for approval in Claude Code. Check the chat "
                                       "before retrying; it may still arrive")
                if not accepted and not held and time.monotonic() > deadline:
                    raise RuntimeError("Claude has not confirmed receiving this voice message. Check the chat before retrying; it may still arrive")
                if accepted and not peer:
                    raise RuntimeError("The Claude desktop session disconnected; check its chat for the result")
                await asyncio.sleep(self.poll_seconds)
        finally:
            await self.close()

    @staticmethod
    def _appended(path, offset):
        if path is None:
            raise RuntimeError("The Claude transcript is unavailable")
        records = []
        with path.open("rb") as stream:
            if stream.seek(0, 2) < offset:
                raise RuntimeError("The Claude transcript changed unexpectedly; check its chat")
            stream.seek(offset)
            while line := stream.readline():
                if not line.endswith(b"\n"):
                    break  # Retry this partial record next time.
                offset = stream.tell()
                try:
                    row = json.loads(line)
                    if isinstance(row, dict):
                        records.append(row)
                except ValueError:
                    continue
        return records, offset

    async def steer(self, text):
        raise ValueError("Live steering is not exposed by Claude Desktop; queue a follow-up or type it in Claude")

    async def respond(self, request_id, response):
        raise ValueError("Answer this request in Claude Code's desktop app")

    async def interrupt(self):
        raise ValueError("Use Stop in Claude Code; disconnecting voice does not stop desktop work")

    async def close(self):
        if self.inbox:
            await self.inbox.close()
            self.inbox = None
