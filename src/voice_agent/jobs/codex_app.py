"""Experimental desktop adapter using Codex's local thread-follower IPC.

This is a private, versioned desktop protocol, not the public app-server API.
The CLI only creates an empty saved chat; the desktop app owns every model turn.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import os
from pathlib import Path
import shutil
import struct
import sys
import uuid

from .backends import CodexBackend, TurnEnded, _arguments, _public_text

VERSIONS = {
    "thread-owner-discovery": 1,
    "thread-follower-start-turn": 2,
    "thread-follower-steer-turn": 1,
    "thread-follower-interrupt-turn": 4,
    "thread-follower-load-complete-history": 1,
    "thread-stream-following-changed": 1,
}
MAX_FRAME = 256 * 1024 * 1024


def codex_executable() -> str:
    packaged = (
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
        "/Applications/Codex.app/Contents/Resources/codex",
    )
    executable = shutil.which("codex") or next((p for p in packaged if os.access(p, os.X_OK)), None)
    if executable is None:
        raise RuntimeError("Install Codex or put its CLI on PATH to create desktop chats")
    return executable


def apply_patches(state: dict, patches: list[dict]) -> dict:
    """Apply the app's Immer patches, including array insertion/removal."""
    for patch in patches:
        path, op = patch["path"], patch["op"]
        if op not in {"add", "remove", "replace"}:
            raise ValueError(f"Unknown Codex desktop patch operation: {op}")
        value = copy.deepcopy(patch.get("value"))
        if not path:
            if op == "remove":
                raise ValueError("Cannot remove the conversation state")
            state = value
            continue
        parent = state
        for key in path[:-1]:
            parent = parent[int(key)] if isinstance(parent, list) else parent[key]
        key = int(path[-1]) if isinstance(parent, list) else path[-1]
        if isinstance(parent, list):
            if op == "add":
                parent.insert(key, value)
            elif op == "remove":
                parent.pop(key)
            else:
                parent[key] = value
        elif op == "remove":
            parent.pop(key, None)
        else:
            parent[key] = value
    return state


def turns(state: dict) -> list[dict]:
    history = (state.get("turnHistory") or {}).get("history")
    if history is not None:
        entities = history.get("entitiesByKey", {})
        return [entities[entry["value"]] for island in history.get("islands", [])
                for entry in island.get("entries", []) if entry["value"] in entities]
    return state.get("turns", [])


class DesktopConnection:
    """One reader routes replies and only the selected chat's broadcasts."""

    def __init__(self, thread: str, socket_path: str | None = None):
        self.thread = thread
        self.socket_path = socket_path or str(Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser() / "ipc/ipc.sock")
        self.client_id = "initializing-client"
        self.owner = None
        self.reader = self.writer = self._task = None
        self.pending = {}
        self.changes = asyncio.Queue()

    async def connect(self):
        try:
            self.reader, self.writer = await asyncio.wait_for(asyncio.open_unix_connection(self.socket_path), 5)
        except (OSError, TimeoutError) as exc:
            raise RuntimeError("Open the Codex desktop app before using --codex-app") from exc
        self._task = asyncio.create_task(self._read())
        result = await self.request("initialize", {"clientType": "voice-agent"})
        self.client_id = result["clientId"]

    async def send(self, message):
        payload = json.dumps(message, ensure_ascii=False).encode()
        if len(payload) > MAX_FRAME:
            raise ValueError("Codex desktop message is too large")
        self.writer.write(struct.pack("<I", len(payload)) + payload)
        await self.writer.drain()

    async def request(self, method, params, *, owner=False, timeout=15):
        request_id = str(uuid.uuid4())
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            message = {"type": "request", "requestId": request_id, "sourceClientId": self.client_id,
                       "version": VERSIONS.get(method, 1 if method.startswith("thread-follower-") else 0),
                       "method": method, "params": params, "timeoutMs": int(timeout * 1000)}
            if owner:
                message["targetClientId"] = self.owner
            await self.send(message)
            response = await asyncio.wait_for(future, timeout + 1)
            if response.get("resultType") != "success":
                raise RuntimeError(f"Codex app: {response.get('error', 'request failed')}")
            if method == "thread-owner-discovery":
                self.owner = response["handledByClientId"]
            return response.get("result", {})
        finally:
            self.pending.pop(request_id, None)

    async def follow(self, following=True):
        await self.send({"type": "broadcast", "method": "thread-stream-following-changed",
                         "sourceClientId": self.client_id, "version": 1,
                         "targetClientIds": [self.owner],
                         "params": {"conversationId": self.thread, "hostId": "local", "following": following}})

    async def _read(self):
        try:
            while True:
                size, = struct.unpack("<I", await self.reader.readexactly(4))
                if not 0 < size <= MAX_FRAME:
                    raise RuntimeError("Invalid Codex desktop frame")
                message = json.loads(await self.reader.readexactly(size))
                kind = message.get("type")
                if kind == "response":
                    future = self.pending.get(message.get("requestId"))
                    if future is not None and not future.done():
                        future.set_result(message)
                elif kind == "client-discovery-request":
                    await self.send({"type": "client-discovery-response", "requestId": message["requestId"],
                                     "response": {"canHandle": False}})
                elif kind == "broadcast" and message.get("method") == "thread-stream-state-changed":
                    params = message.get("params", {})
                    if (params.get("hostId") == "local" and params.get("conversationId") == self.thread
                            and message.get("sourceClientId") == self.owner
                            and (message.get("targetClientIds") is None or self.client_id in message["targetClientIds"])):
                        if message.get("version") != 11:
                            raise RuntimeError("This Codex app version changed its desktop protocol; use CLI mode")
                        await self.changes.put(params["change"])
                elif (kind == "broadcast" and message.get("method") == "client-status-changed"
                      and message.get("params", {}).get("clientId") == self.owner
                      and message["params"].get("status") == "disconnected"):
                    raise RuntimeError("The Codex desktop chat owner disconnected")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = RuntimeError(f"Codex desktop connection lost: {exc}")
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(error)
            await self.changes.put(error)

    async def close(self):
        if self.writer is not None:
            if self.owner is not None:
                with contextlib.suppress(Exception):
                    await self.follow(False)
            self.writer.close()
            with contextlib.suppress(Exception):
                await self.writer.wait_closed()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self.writer = self.reader = self._task = None


class CodexAppBackend:
    def __init__(self):
        self.connection = None
        self.thread = self.turn = None
        self.state = {}
        self.revision = None
        self._requests = {}
        self._trace = {}
        self._reported = set()
        self._running = False

    async def _new_thread(self, cwd, title):
        # No prompt or inference is sent to this process. The app resumes the
        # empty persisted chat with its own tools, integrations and permissions.
        bootstrap = CodexBackend()
        try:
            await bootstrap.io.start(codex_executable(), "app-server", cwd=cwd)
            await asyncio.wait_for(bootstrap._call("initialize", {"clientInfo": {
                "name": "hf_voice_agent", "version": "0.1.0"}}), 30)
            await bootstrap.io.send({"method": "initialized", "params": {}})
            data = await asyncio.wait_for(bootstrap._call("thread/start", {
                "cwd": cwd, "approvalPolicy": "on-request", "approvalsReviewer": "auto_review",
                "sandbox": "workspace-write"}), 30)
            # Naming persists the otherwise empty chat before the bootstrap
            # exits, allowing the desktop app to load it immediately.
            await asyncio.wait_for(bootstrap._call("thread/name/set", {
                "threadId": data["thread"]["id"], "name": "Voice: " + " ".join(title.split())[:70]}), 15)
            return data["thread"]["id"]
        finally:
            await bootstrap.close()

    async def _connect(self, cwd, session_id, title):
        if sys.platform != "darwin":
            raise RuntimeError("Experimental --codex-app currently supports macOS")
        self.thread = session_id or await self._new_thread(cwd, title)
        self.connection = DesktopConnection(self.thread)
        await self.connection.connect()
        process = await asyncio.create_subprocess_exec("open", f"codex://threads/{self.thread}")
        if await process.wait():
            raise RuntimeError("Could not open the chat in the Codex desktop app")
        async with asyncio.timeout(30):
            while True:
                try:
                    await self.connection.request("thread-owner-discovery", {
                        "hostId": "local", "conversationId": self.thread}, timeout=5)
                    break
                except TimeoutError:
                    await asyncio.sleep(0.25)
                except RuntimeError as exc:
                    if not any(reason in str(exc) for reason in ("no-client-found", "request-timeout")):
                        raise
                    await asyncio.sleep(0.25)
            await self.connection.follow()
            while not self.state:
                await self._update()

    async def _update(self):
        change = await self.connection.changes.get()
        if isinstance(change, Exception):
            raise change
        if change["type"] == "snapshot":
            self.state = change["conversationState"]
        elif change["type"] == "patches":
            if change["baseRevision"] != self.revision:
                # Ask the owner for a fresh snapshot rather than guessing after
                # a missed revision. This never starts an additional model turn.
                await self._control("thread-follower-load-complete-history")
                return
            self.state = apply_patches(self.state, change["patches"])
        else:
            raise RuntimeError("Unknown Codex desktop state update")
        self.revision = change["revision"]

    async def _control(self, method, **params):
        return await self.connection.request(method, {"conversationId": self.thread, **params}, owner=True)

    async def run(self, prompt, cwd, session_id, emit):
        if self.connection is None:
            await self._connect(cwd, session_id, prompt)
        await emit("job_progress", "Codex desktop app connected", session_id=self.thread)
        try:
            existing = next((t for t in reversed(turns(self.state)) if t.get("status") == "inProgress"), None)
            if existing is not None:
                # A chat selected from history can already be doing work that
                # voice did not start. Observe it and queue behind it; stopping
                # this waiting job must not interrupt that pre-existing work.
                await emit("job_progress", "Waiting for the current Codex turn; your instruction is queued in this chat")
                existing_id = existing.get("turnId") or existing.get("id")
                while existing.get("status") == "inProgress":
                    await self._progress(existing, emit)
                    await self._update()
                    existing = next((t for t in turns(self.state) if (t.get("turnId") or t.get("id")) == existing_id), existing)
                await self._progress(existing, emit)
                if existing.get("status") != "completed":
                    raise RuntimeError("The previous Codex turn stopped or failed; your queued instruction was not sent")
            client_id = str(uuid.uuid4())
            request = {"threadId": self.thread, "input": [{"type": "text", "text": prompt, "text_elements": []}],
                       "clientUserMessageId": client_id}
            result = await self._control("thread-follower-start-turn", turnStart={"request": request})
            self.turn = (result.get("result", {}).get("turn") or {}).get("id")
            self._running = True
            await emit("job_input", "")
            while True:
                candidates = turns(self.state)
                active = next((t for t in reversed(candidates) if t.get("params", {}).get("clientUserMessageId") == client_id
                               or self.turn is not None and t.get("turnId") == self.turn), None)
                if active is not None:
                    self.turn = active.get("turnId") or self.turn
                    await self._progress(active, emit)
                    if active.get("status") != "inProgress":
                        final = next((i.get("text", "") for i in reversed(active.get("items", []))
                                      if i.get("type") == "agentMessage"), "")
                        return {"session_id": self.thread,
                                "state": "completed" if active.get("status") == "completed" else "failed",
                                "message": final or (active.get("error") or {}).get("message") or "Codex turn ended"}
                await self._update()
        finally:
            self._running = False
            self.turn = None
            # The app may continue receiving typed messages after our turn.
            # Reconnect to a fresh snapshot on the next voice follow-up instead
            # of accumulating another client's updates while this job is idle.
            await self.close()

    async def _progress(self, turn, emit):
        for item in turn.get("items", []):
            ident, kind = str(item.get("id", "")), item.get("type")
            if kind == "agentMessage":
                text, stream, title = item.get("text", ""), "assistant", None
            elif kind in {"commandExecution", "fileChange", "mcpToolCall", "dynamicToolCall"}:
                title = item.get("command") or item.get("tool") or kind
                text, stream = _arguments(item.get("command") or item.get("changes") or item.get("arguments") or {}), "tool"
                output = item.get("aggregatedOutput") or _public_text((item.get("result") or {}).get("content"))
                if output and self._trace.get(ident + ":output") != output:
                    self._trace[ident + ":output"] = output
                    await emit("job_trace", output, stream="output", entry_id=ident + ":output", title=title)
            else:
                continue  # Never expose reasoning, binary data, or unrelated chats.
            if text and self._trace.get(ident) != text:
                self._trace[ident] = text
                await emit("job_trace", text, stream=stream, entry_id=ident, title=title)
                if stream == "tool":
                    await emit("job_progress", str(title))
            if (stream == "assistant" and text and ident not in self._reported
                    and (item.get("completedAtMs") is not None or turn.get("status") != "inProgress")):
                self._reported.add(ident)
                await emit("job_progress", text)
        current = {str(r["id"]): r for r in self.state.get("requests", [])}
        for ident, req in current.items():
            if ident not in self._requests:
                params = req.get("params", {})
                message = "; ".join(q.get("question", "") for q in params.get("questions", []))
                await emit("job_waiting", message or params.get("reason") or "Codex needs your input in the desktop app",
                           request={**req, "id": ident})
        resolved = set(self._requests) - set(current)
        self._requests = current
        if resolved:
            await emit("job_requests_resolved", "Answered in Codex", request_ids=list(resolved))

    async def steer(self, text):
        if not self._running or not self.turn:
            raise TurnEnded("Codex desktop turn already ended")
        ident = str(uuid.uuid4())
        restore = {"id": ident, "text": text, "cwd": self.state.get("cwd"),
                   "context": {"workspaceRoots": [self.state.get("cwd")],
                               "collaborationMode": self.state.get("latestCollaborationMode")}}
        try:
            await self._control("thread-follower-steer-turn", input=[{"type": "text", "text": text, "text_elements": []}],
                                restoreMessage=restore, clientUserMessageId=ident)
        except RuntimeError as exc:
            if "active turn already ended" in str(exc):
                raise TurnEnded(str(exc)) from exc
            raise

    async def respond(self, request_id, response):
        req = self._requests.get(request_id)
        if req is None:
            raise ValueError("This Codex request is no longer pending")
        routes = {"item/commandExecution/requestApproval": ("command-approval-decision", "decision"),
                  "item/fileChange/requestApproval": ("file-approval-decision", "decision"),
                  "item/permissions/requestApproval": ("permissions-request-approval-response", "response"),
                  "item/tool/requestUserInput": ("submit-user-input", "response"),
                  "mcpServer/elicitation/request": ("submit-mcp-server-elicitation-response", "response")}
        route = routes.get(req.get("method"))
        if route is None:
            raise ValueError("Answer this request in the Codex desktop app")
        suffix, key = route
        await self._control("thread-follower-" + suffix, requestId=req["id"],
                            **{key: response["decision"] if key == "decision" else response})

    async def interrupt(self):
        if self._running and self.turn:
            await self._control("thread-follower-interrupt-turn", mode="user-stop", expectedTurnId=self.turn)

    async def close(self):
        # Only disconnect this follower. Never terminate the desktop app/server.
        if self.connection is not None:
            await self.connection.close()
            self.connection = None
        self._running = False
        self.state = {}
        self.revision = None
        self._requests.clear()
