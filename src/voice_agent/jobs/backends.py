"""Native local interfaces. Imports and inference are deferred until job start."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import uuid


def _public_text(content):
    """Only public text/content blocks, never reasoning, images or binary data."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(filter(None, (_public_text(value) for value in content)))
    if isinstance(content, dict):
        kind = content.get("type")
        if kind == "text":
            return content.get("text", "")
        if kind == "content":  # ACP wraps public output content
            return _public_text(content.get("content"))
        if kind == "diff":
            return f"{content.get('path', '')}\n--- before\n{content.get('oldText') or ''}\n+++ after\n{content.get('newText') or ''}"
    return ""


def _arguments(value):
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)


class SteeringUnsupported(RuntimeError):
    """Native mid-turn input is unavailable; the manager may interrupt instead."""


class SteeringRequiresQueue(RuntimeError):
    """The adapter cannot safely steer or interrupt; queue after the active turn."""


class TurnEnded(RuntimeError):
    """A steering request raced with the end of its expected turn."""


class Process:
    """Own only subprocesses created here; never use saved PIDs on restart."""

    def __init__(self):
        self.process = None
        self.stderr = ""
        self._stderr_task = None

    async def start(self, *args: str, cwd: str) -> None:
        options = {"start_new_session": True} if os.name == "posix" else {}
        self.process = await asyncio.create_subprocess_exec(
            *args, cwd=cwd, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=1024 * 1024, **options,
        )

        async def drain():
            while chunk := await self.process.stderr.read(4096):
                self.stderr = (self.stderr + chunk.decode(errors="replace"))[-4000:]

        self._stderr_task = asyncio.create_task(drain())

    async def send(self, message: dict) -> None:
        if not self.process or self.process.returncode is not None:
            raise RuntimeError("Agent process is not running")
        self.process.stdin.write((json.dumps(message) + "\n").encode())
        await self.process.stdin.drain()

    async def read(self) -> dict:
        line = await self.process.stdout.readline()
        if not line:
            code = await self.process.wait()
            raise RuntimeError(f"Agent control connection closed (exit {code})")
        return json.loads(line)

    async def close(self) -> None:
        proc = self.process
        if proc is not None:
            if proc.returncode is None:
                try:
                    if os.name == "posix":
                        os.killpg(proc.pid, signal.SIGTERM)
                    else:
                        proc.terminate()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3)
                except asyncio.TimeoutError:
                    try:
                        if os.name == "posix":
                            os.killpg(proc.pid, signal.SIGKILL)
                        else:
                            proc.kill()
                    except ProcessLookupError:
                        pass
                    await proc.wait()
            self.process = None
        if self._stderr_task:
            self._stderr_task.cancel()
            await asyncio.gather(self._stderr_task, return_exceptions=True)


class CodexBackend:
    def __init__(self):
        self.io = Process()
        self.thread = None
        self.turn = None
        self._id = 0
        self._requests = {}
        self._pending = {}
        self._control_ids = set()
        self._reading = False
        self._turn_ready = asyncio.Event()

    async def _running_call(self, method, params):
        """Only run() reads stdout; it routes control replies to these futures."""
        self._id += 1
        request_id = self._id
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        self._control_ids.add(request_id)
        try:
            await self.io.send({"id": request_id, "method": method, "params": params})
            return await asyncio.wait_for(asyncio.shield(future), 10)
        finally:
            self._pending.pop(request_id, None)
            if not future.done():
                future.cancel()

    async def steer(self, text):
        if not self._reading:
            raise TurnEnded("Codex turn already ended")
        await asyncio.wait_for(self._turn_ready.wait(), 3)
        if not self.turn or not self._reading:
            raise TurnEnded("Codex turn already ended")
        await self._running_call("turn/steer", {"threadId": self.thread, "expectedTurnId": self.turn,
                                                "input": [{"type": "text", "text": text}]})

    async def _call(self, method, params):
        self._id += 1
        request_id = self._id
        await self.io.send({"id": request_id, "method": method, "params": params})
        while True:
            item = await self.io.read()
            if item.get("id") == request_id and "method" not in item:
                if "error" in item:
                    raise RuntimeError(item["error"].get("message", "Codex request failed"))
                return item.get("result", {})
            # Requests before a turn (e.g. hooks during initialization) cannot
            # be left unanswered; return an explicit unsupported response.
            if "id" in item and "method" in item:
                await self.io.send({"id": item["id"], "error": {
                    "code": -32601, "message": "Request unavailable during initialization"}})

    async def run(self, prompt, cwd, session_id, emit, *, model=None):
        if not self.io.process:
            await self.io.start("codex", "app-server", cwd=cwd)
            await asyncio.wait_for(self._call("initialize", {"clientInfo": {
                "name": "hf_voice_agent", "version": "0.1.0"}}), 30)
            await self.io.send({"method": "initialized", "params": {}})
            method = "thread/resume" if session_id else "thread/start"
            # Apply the same mode on new and resumed sessions. Automatic review
            # needs an interactive policy and an enforceable sandbox boundary.
            params = {"cwd": cwd, "approvalPolicy": "on-request",
                      "approvalsReviewer": "auto_review", "sandbox": "workspace-write"}
            if model:
                params["model"] = model
            if session_id:
                params["threadId"] = session_id
            data = await self._call(method, params)
            self.thread = data["thread"]["id"]
        await emit("job_progress", "Codex session connected", session_id=self.thread)
        self._id += 1
        # Read notifications immediately: a short turn may complete before its
        # start RPC acknowledgement is observed.
        await self.io.send({"id": self._id, "method": "turn/start", "params": {
            "threadId": self.thread, "input": [{"type": "text", "text": prompt}]}})
        await emit("job_input", "")
        self._reading = True
        self._turn_ready.clear()
        try:
            final = ""
            while True:
                item = await self.io.read()
                method, params = item.get("method", ""), item.get("params", {})
                if "id" in item and not method and item["id"] in self._control_ids:
                    future = self._pending.get(item["id"])
                    if future is not None and not future.done():
                        if "error" in item:
                            error = item["error"]
                            kind = SteeringUnsupported if error.get("code") == -32601 else RuntimeError
                            future.set_exception(kind(error.get("message", "Codex control request failed")))
                        else:
                            future.set_result(item.get("result", {}))
                    continue  # late/unobserved control replies must never fail the job
                if "error" in item and "method" not in item:
                    raise RuntimeError(item["error"].get("message", "Codex request failed"))
                if "id" in item and method:
                    self._requests[str(item["id"])] = item["id"]
                    message = params.get("reason") or "Codex needs your input"
                    if method == "item/tool/requestUserInput":
                        message = "; ".join(q.get("question", "") for q in params.get("questions", [])) or message
                    await emit("job_waiting", message,
                               request={"id": str(item["id"]), "method": method, "params": params})
                elif method == "turn/started":
                    self.turn = params["turn"]["id"]
                    self._turn_ready.set()
                elif method in {"item/agentMessage/delta", "item/commandExecution/outputDelta"}:
                    output = method == "item/commandExecution/outputDelta"
                    await emit("job_trace", params.get("delta", ""),
                               stream="output" if output else "assistant", append=True,
                               entry_id=str(params.get("itemId")) + (":output" if output else ""))
                elif method in {"item/started", "item/completed"}:
                    value = params.get("item", {})
                    ident, kind = str(value.get("id") or uuid.uuid4().hex), value.get("type")
                    if kind == "agentMessage" and method == "item/completed":
                        final = value.get("text", "")
                        await emit("job_trace", final, stream="assistant", entry_id=ident)
                        await emit("job_progress", final)
                    elif kind in {"commandExecution", "fileChange", "mcpToolCall"}:
                        title = value.get("command") or value.get("tool") or kind
                        args = value.get("command") or value.get("changes") or value.get("arguments") or {}
                        await emit("job_trace", _arguments(args), stream="tool", entry_id=ident, title=title)
                        if method == "item/completed":
                            output = value.get("aggregatedOutput") if kind == "commandExecution" else (
                                _public_text((value.get("result") or {}).get("content")) if kind == "mcpToolCall" else "")
                            if output is not None and output != "":
                                await emit("job_trace", output, stream="output", entry_id=ident + ":output", title=title)
                            if value.get("error"):
                                await emit("job_trace", _arguments(value["error"]), stream="error", entry_id=ident + ":error", title=title)
                        await emit("job_progress", title)
                elif method == "turn/completed":
                    turn = params["turn"]
                    self.turn = None
                    self._requests.clear()
                    status = turn.get("status")
                    return {"session_id": self.thread,
                            "state": "completed" if status == "completed" else "failed",
                            "message": final or (turn.get("error") or {}).get("message")
                            or f"Codex turn {status}"}
        finally:
            self._reading = False
            self.turn = None
            self._turn_ready.set()  # also release a steer that raced with startup/completion
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(TurnEnded("Codex turn ended before the control reply"))


    async def respond(self, request_id, response):
        if request_id not in self._requests:
            raise ValueError("Unknown Codex request")
        await self.io.send({"id": self._requests[request_id], "result": response})
        self._requests.pop(request_id, None)

    async def interrupt(self):
        if self.thread and self.turn:
            await self._running_call("turn/interrupt", {"threadId": self.thread, "turnId": self.turn})

    async def close(self):
        await self.io.close()
        self.thread = self.turn = None
        self._requests.clear()


# The SDK rejects any CLI message over 1 MB by default, and one Read of a
# screenshot returns the whole image as base64 in a single message.
CLAUDE_MAX_MESSAGE_BYTES = 64 * 1024 * 1024


class ClaudeBackend:
    def __init__(self):
        self.client = None
        self.session_id = None
        self._requests = {}

    async def run(self, prompt, cwd, session_id, emit, *, model=None):
        try:
            import claude_agent_sdk as sdk
        except ImportError:
            raise RuntimeError("Install claude-agent-sdk to run Claude Code") from None
        if self.client is None:
            async def can_use_tool(name, inputs, context):
                request_id = uuid.uuid4().hex
                future = asyncio.get_running_loop().create_future()
                self._requests[request_id] = future
                await emit("job_waiting", getattr(context, "title", None) or f"Allow {name}?",
                           request={"id": request_id, "method": "permission",
                                    "tool": name, "input": inputs})
                try:
                    answer = await future
                    if answer.get("decision") == "allow":
                        return sdk.PermissionResultAllow(updated_input=inputs)
                    return sdk.PermissionResultDeny(message=answer.get("message", "Denied by the user"))
                finally:
                    self._requests.pop(request_id, None)

            options = {"cwd": cwd, "permission_mode": "auto", "can_use_tool": can_use_tool,
                       "include_partial_messages": True,
                       "max_buffer_size": CLAUDE_MAX_MESSAGE_BYTES}
            if model:
                options["model"] = model
            if session_id:
                options["resume"] = session_id
            self.client = sdk.ClaudeSDKClient(options=sdk.ClaudeAgentOptions(**options))
            await self.client.connect()
        await self.client.query(prompt)
        await emit("job_input", "")
        final = ""
        stream_mid, blocks = None, {}
        async for message in self.client.receive_response():
            if isinstance(message, sdk.SystemMessage) and message.subtype == "init":
                self.session_id = message.data.get("session_id")
                await emit("job_progress", "Claude Code session connected", session_id=self.session_id)
            elif isinstance(message, sdk.StreamEvent):
                event = message.event
                kind = event.get("type")
                if kind == "message_start":
                    stream_mid = (event.get("message") or {}).get("id") or message.uuid
                elif kind == "content_block_start":
                    index, block = event.get("index", 0), event.get("content_block") or {}
                    if block.get("type") == "text":
                        text = block.get("text", "")
                        blocks[(stream_mid, index)] = {"type": "text", "text": text[:16000]}
                        await emit("job_trace", text, stream="assistant", entry_id=f"{stream_mid}:text:{index}")
                    elif block.get("type") == "tool_use":
                        blocks[(stream_mid, index)] = block
                        await emit("job_trace", "", stream="tool", entry_id=block["id"], title=block["name"])
                elif kind == "content_block_delta":
                    index, delta = event.get("index", 0), event.get("delta") or {}
                    block = blocks.get((stream_mid, index), {})
                    if block.get("type") == "text" and delta.get("type") == "text_delta":
                        text = delta.get("text", "")
                        block["text"] = (block["text"] + text)[:16000]
                        await emit("job_trace", text, stream="assistant", append=True,
                                   entry_id=f"{stream_mid}:text:{index}")
                    elif block.get("type") == "tool_use" and delta.get("type") == "input_json_delta":
                        await emit("job_trace", delta.get("partial_json", ""), stream="tool", append=True,
                                   entry_id=block["id"], title=block["name"])
            elif isinstance(message, sdk.AssistantMessage):
                mid = getattr(message, "message_id", None) or getattr(message, "uuid", None) or uuid.uuid4().hex
                for index, block in enumerate(message.content):
                    if isinstance(block, sdk.TextBlock):
                        final = block.text
                        # SDK complete messages may contain just one API block;
                        # its list index can differ from the streamed block index.
                        streamed = next((i for (m, i), b in blocks.items() if m == mid
                                         and b.get("type") == "text" and b.get("text") == block.text[:16000]), index)
                        await emit("job_trace", block.text, stream="assistant", entry_id=f"{mid}:text:{streamed}")
                        await emit("job_progress", block.text)
                    elif isinstance(block, sdk.ToolUseBlock):
                        await emit("job_trace", _arguments(block.input), stream="tool", entry_id=block.id, title=block.name)
                        await emit("job_progress", f"Using {block.name}")
            elif isinstance(message, sdk.UserMessage) and isinstance(message.content, list):
                for block in message.content:
                    if isinstance(block, sdk.ToolResultBlock):
                        text = _public_text(block.content)
                        if text:
                            await emit("job_trace", text, stream="error" if block.is_error else "output",
                                       entry_id=block.tool_use_id + ":output")
            elif isinstance(message, sdk.ResultMessage):
                self.session_id = message.session_id
                return {"session_id": self.session_id,
                        "state": "failed" if message.is_error else "completed",
                        "message": message.result or final or message.subtype}
        raise RuntimeError("Claude Code disconnected without a result")

    async def respond(self, request_id, response):
        future = self._requests.get(request_id)
        if future is None or future.done():
            raise ValueError("Unknown Claude request")
        if response.get("decision") not in {"allow", "deny"}:
            raise ValueError("Claude permission decision must be allow or deny")
        future.set_result(response)

    async def interrupt(self):
        if self.client:
            for future in list(self._requests.values()):
                if not future.done():
                    future.set_result({"decision": "deny", "message": "Turn interrupted"})
            await self.client.interrupt()

    async def close(self):
        for future in list(self._requests.values()):
            future.cancel()
        self._requests.clear()
        if self.client:
            client, self.client = self.client, None
            await client.disconnect()


class OpenCodeBackend:
    def __init__(self):
        self.io = Process()
        self.http = None
        self.session_id = None
        self._requests = {}

    async def _request(self, method, path, **kwargs):
        response = await self.http.request(method, path, **kwargs)
        response.raise_for_status()
        return response.json() if response.content else None

    async def _connect(self, cwd, session_id):
        try:
            import httpx
        except ImportError:
            raise RuntimeError("Install httpx to run OpenCode") from None
        await self.io.start("opencode", "serve", "--hostname", "127.0.0.1", "--port", "0", cwd=cwd)
        async with asyncio.timeout(30):
            while True:
                line = await self.io.process.stdout.readline()
                if not line:
                    raise RuntimeError("OpenCode server exited during startup")
                match = re.search(rb"http://127\.0\.0\.1:(\d+)", line)
                if match:
                    break
        password = os.environ.get("OPENCODE_SERVER_PASSWORD")
        auth = (os.environ.get("OPENCODE_SERVER_USERNAME", "opencode"), password) if password else None
        self.http = httpx.AsyncClient(base_url=f"http://127.0.0.1:{match[1].decode()}",
                                      auth=auth, timeout=30)
        # Keep draining logs after the startup address; an unattended stdout
        # pipe must never block the coding server.
        self._stdout_task = asyncio.create_task(self._drain_stdout())
        data = await self._request("GET", f"/session/{session_id}") if session_id else await self._request("POST", "/session", json={})
        self.session_id = data["id"]

    async def _drain_stdout(self):
        while await self.io.process.stdout.read(4096):
            pass

    async def run(self, prompt, cwd, session_id, emit):
        if self.http is None:
            await self._connect(cwd, session_id)
        await emit("job_progress", "OpenCode session connected", session_id=self.session_id)
        # Subscribe before prompting, so even a fast completion is observed.
        final = ""
        failure = None
        started = False
        roles, text_parts, tools = {}, {}, {}
        async with self.http.stream("GET", "/event", timeout=None) as stream:
            stream.raise_for_status()
            await self._request("POST", f"/session/{self.session_id}/prompt_async",
                                json={"parts": [{"type": "text", "text": prompt}]})
            await emit("job_input", "")
            async for line in stream.aiter_lines():
                if not line.startswith("data:"):
                    continue
                event = json.loads(line[5:].strip())
                kind = event.get("type")
                props = event.get("properties", event.get("data", {}))
                sid = props.get("sessionID") or props.get("part", {}).get("sessionID") or props.get("info", {}).get("sessionID")
                if sid != self.session_id:
                    continue
                if kind == "session.status":
                    status = props.get("status", {}).get("type")
                    if status in {"busy", "retry"}:
                        started = True
                    elif status == "idle" and started:
                        return {"session_id": self.session_id,
                                "state": "failed" if failure else "completed",
                                "message": failure or final or "OpenCode turn finished"}
                elif kind == "session.error":
                    failure = json.dumps(props.get("error", {}))
                    return {"session_id": self.session_id, "state": "failed", "message": failure}
                elif kind == "message.updated":
                    info = props.get("info", {})
                    roles[info.get("id")] = info.get("role")
                elif kind == "message.part.delta":
                    ident = props.get("partID")
                    if props.get("field") == "text" and ident in text_parts:
                        delta = props.get("delta", "")
                        text_parts[ident] += delta
                        final = text_parts[ident]
                        await emit("job_trace", delta, stream="assistant", entry_id=ident, append=True)
                elif kind == "message.part.updated":
                    part = props.get("part", {})
                    ident = part.get("id") or uuid.uuid4().hex
                    if part.get("type") == "text" and roles.get(part.get("messageID")) == "assistant":
                        # Ignore user prompt echoes in the public progress log.
                        if part.get("text") != prompt:
                            final = part.get("text", "")
                            text_parts[ident] = final
                            await emit("job_trace", final, stream="assistant", entry_id=ident)
                            await emit("job_progress", final)
                    elif part.get("type") == "tool":
                        state, title = part.get("state") or {}, part.get("tool", "tool")
                        if "input" in state:
                            args = _arguments(state["input"])
                            if tools.get(ident) != args:
                                tools[ident] = args
                                await emit("job_trace", args, stream="tool", entry_id=ident, title=title)
                        output = state.get("output") or (state.get("metadata") or {}).get("output")
                        if output:
                            await emit("job_trace", _public_text(output), stream="output", entry_id=ident + ":output", title=title)
                        if state.get("error"):
                            await emit("job_trace", str(state["error"]), stream="error", entry_id=ident + ":error", title=title)
                        await emit("job_progress", f"Using {part.get('tool', 'tool')}")
                elif kind in {"permission.asked", "permission.updated", "question.asked"}:
                    request_id = props.get("id")
                    if request_id:
                        if kind != "question.asked":
                            # Match `opencode run --auto`: the server enforces
                            # explicit denies before emitting a permission ask.
                            await self._request("POST", f"/permission/{request_id}/reply",
                                                json={"reply": "once"})
                            continue
                        self._requests[request_id] = "question"
                        message = "; ".join(q.get("question", "") for q in props.get("questions", []))
                        await emit("job_waiting", message or "OpenCode has a question",
                                   request={"id": request_id, "method": "question", "params": props})
        raise RuntimeError("OpenCode event stream disconnected without a result")

    async def respond(self, request_id, response):
        if request_id not in self._requests:
            raise ValueError("Unknown OpenCode request")
        if self._requests[request_id] == "question":
            await self._request("POST", f"/question/{request_id}/reply", json=response)
        else:
            # Accept the host's common spelling, but use the current native API.
            reply = response.get("reply", response.get("response"))
            if reply not in {"once", "always", "reject"}:
                raise ValueError("OpenCode reply must be once, always or reject")
            await self._request("POST", f"/permission/{request_id}/reply", json={"reply": reply})
        self._requests.pop(request_id, None)

    async def interrupt(self):
        if self.http and self.session_id:
            await self._request("POST", f"/session/{self.session_id}/abort")

    async def close(self):
        task = getattr(self, "_stdout_task", None)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self.http:
            await self.http.aclose()
            self.http = None
        await self.io.close()
        self._requests.clear()


class HermesBackend:
    def __init__(self):
        self.io = Process()
        self.session_id = None
        self._id = 0
        self._requests = {}

    async def _call(self, method, params):
        self._id += 1
        request_id = self._id
        await self.io.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        while True:
            item = await self.io.read()
            if item.get("id") == request_id and "method" not in item:
                if "error" in item:
                    raise RuntimeError(item["error"].get("message", "Hermes request failed"))
                return item.get("result", {})
            if "id" in item and "method" in item:
                await self.io.send({"jsonrpc": "2.0", "id": item["id"], "error": {
                    "code": -32601, "message": "Request unavailable during initialization"}})

    async def run(self, prompt, cwd, session_id, emit):
        if not self.io.process:
            await self.io.start("hermes", "acp", cwd=cwd)
            await asyncio.wait_for(self._call("initialize", {
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False},
                                       "terminal": False, "elicitation": {"form": {}}},
                "clientInfo": {"name": "hf_voice_agent", "version": "0.1.0"},
            }), 30)
            method = "session/resume" if session_id else "session/new"
            params = {"cwd": cwd, "mcpServers": []}
            if session_id:
                params["sessionId"] = session_id
            data = await self._call(method, params)
            self.session_id = data.get("sessionId") or session_id
            # Auto-approve session file edits (sensitive paths and dangerous
            # commands still ask via session/request_permission).
            await self._call("session/set_mode", {"sessionId": self.session_id, "modeId": "dont_ask"})
        await emit("job_progress", "Hermes session connected", session_id=self.session_id)
        self._id += 1
        prompt_id = self._id
        await self.io.send({"jsonrpc": "2.0", "id": prompt_id, "method": "session/prompt", "params": {
            "sessionId": self.session_id, "prompt": [{"type": "text", "text": prompt}]}})
        await emit("job_input", "")
        final = ""
        current_msg_id = None
        tool_titles = {}
        while True:
            item = await self.io.read()
            if item.get("id") == prompt_id and "method" not in item:
                self._requests.clear()
                if "error" in item:
                    raise RuntimeError(item["error"].get("message", "Hermes request failed"))
                result = item.get("result") or {}
                stop = result.get("stopReason", "end_turn")
                failed = stop in {"refusal", "error"} or final.startswith("Error:")
                return {"session_id": self.session_id,
                        "state": "failed" if failed else "completed",
                        "message": final or f"Hermes turn {stop}"}
            method, params = item.get("method", ""), item.get("params") or {}
            if method == "session/update":
                update = params.get("update") or {}
                kind = update.get("sessionUpdate")
                if kind == "agent_message_chunk":
                    content = update.get("content") or {}
                    if content.get("type") == "text" and content.get("text"):
                        msg_id = update.get("messageId")
                        if msg_id != current_msg_id:
                            current_msg_id, final = msg_id, ""
                        final += content["text"]
                        await emit("job_trace", content["text"], stream="assistant", append=True,
                                   entry_id=str(current_msg_id or "assistant"))
                        await emit("job_progress", final)
                elif kind in {"tool_call", "tool_call_update"}:
                    ident = str(update.get("toolCallId") or uuid.uuid4().hex)
                    title = update.get("title") or tool_titles.get(ident) or update.get("kind") or "Tool"
                    tool_titles[ident] = title
                    text = _public_text(update.get("content"))
                    if kind == "tool_call" or update.get("rawInput") is not None:
                        args = _arguments(update["rawInput"]) if update.get("rawInput") is not None else text
                        await emit("job_trace", args, stream="tool", entry_id=ident, title=title)
                    if not text and kind == "tool_call_update":
                        text = _public_text(update.get("rawOutput"))
                    if text and kind == "tool_call_update":
                        await emit("job_trace", text, stream="output", entry_id=ident + ":output", title=title)
                    if update.get("status") in {None, "pending", "in_progress"} and update.get("title"):
                        await emit("job_progress", f"Using {update['title']}")
            elif "id" in item and method:
                req_id = str(item["id"])
                if method == "session/request_permission":
                    tc = params.get("toolCall") or {}
                    options = params.get("options") or []
                    is_clarify = str(tc.get("toolCallId", "")).startswith("clarify-")
                    self._requests[req_id] = {"id": item["id"], "method": method,
                                              "kind": "question" if is_clarify else "permission",
                                              "options": options}
                    if is_clarify:
                        await emit("job_waiting", tc.get("title") or "Hermes has a question",
                                   request={"id": req_id, "method": "question", "params": params})
                    else:
                        raw = tc.get("rawInput") or {}
                        args = raw.get("arguments") if isinstance(raw.get("arguments"), dict) else raw
                        inp = ({"command": args["command"]} if "command" in args
                               else ({"file_path": args["path"]} if "path" in args else args))
                        await emit("job_waiting", tc.get("title") or "Hermes needs permission",
                                   request={"id": req_id, "method": "permission",
                                            "tool": tc.get("kind") or "tool", "input": inp})
                elif method == "elicitation/create":
                    schema = ((params.get("requestedSchema") or {}).get("properties") or {}).get("answer") or {}
                    self._requests[req_id] = {"id": item["id"], "method": method, "kind": "question",
                                              "multi": schema.get("type") == "array"}
                    await emit("job_waiting", params.get("message") or "Hermes has a question",
                               request={"id": req_id, "method": "question", "params": params})
                else:
                    await self.io.send({"jsonrpc": "2.0", "id": item["id"], "error": {
                        "code": -32601, "message": f"Unsupported method {method}"}})

    async def respond(self, request_id, response):
        if request_id not in self._requests:
            raise ValueError("Unknown Hermes request")
        req = self._requests[request_id]
        if req["method"] == "elicitation/create":
            if "action" in response:
                result = response
            elif "answers" in response and response["answers"]:
                first = response["answers"][0]
                choices = [str(x) for x in first] if isinstance(first, list) else [str(first)]
                ans = choices if req.get("multi") else (choices[0] if choices else "")
                result = {"action": "accept", "content": {"answer": ans}}
            elif "answer" in response:
                ans = response["answer"]
                if req.get("multi") and not isinstance(ans, list):
                    ans = [str(ans)] if ans != "" else []
                elif not req.get("multi") and isinstance(ans, list):
                    ans = ans[0] if ans else ""
                result = {"action": "accept", "content": {"answer": ans}}
            else:
                raise ValueError("Hermes question response needs action or answer")
        elif req.get("kind") == "question":
            if "outcome" in response:
                result = response
            else:
                options = req.get("options") or []
                action = response.get("action")
                if action in {"decline", "cancel"}:
                    val = "skip"
                elif "answers" in response and response["answers"]:
                    first = response["answers"][0]
                    val = first[0] if isinstance(first, list) and first else first
                elif "answer" in response:
                    ans = response["answer"]
                    val = ans[0] if isinstance(ans, list) and ans else ans
                elif isinstance(response.get("content"), dict) and "answer" in response["content"]:
                    ans = response["content"]["answer"]
                    val = ans[0] if isinstance(ans, list) and ans else ans
                else:
                    raise ValueError("Hermes question response needs action or answer")
                target = "skip" if val in {"", None, "skip", "Skip"} else str(val)
                option_id = next((o["optionId"] for o in options
                                  if o.get("optionId") == target or o.get("name") == target
                                  or str(o.get("name", "")).lower() == target.lower()), None)
                if option_id is None and target == "skip":
                    option_id = next((o["optionId"] for o in options
                                      if str(o.get("kind", "")).startswith("reject")), "skip")
                if option_id is None:
                    raise ValueError(f"Unknown Hermes clarify answer: {val}")
                result = {"outcome": {"outcome": "selected", "optionId": option_id}}
        else:
            if "outcome" in response:
                result = response
            else:
                decision = response.get("decision") or response.get("reply")
                if decision not in {"allow", "accept", "once", "always", "deny", "decline", "reject"}:
                    raise ValueError("Hermes permission decision must be allow or deny")
                allow = decision in {"allow", "accept", "once", "always"}
                prefix, default_id = ("allow", "allow_once") if allow else ("reject", "deny")
                option_id = next((o["optionId"] for o in req.get("options") or []
                                  if str(o.get("kind", "")).startswith(prefix)), default_id)
                result = {"outcome": {"outcome": "selected", "optionId": option_id}}
        await self.io.send({"jsonrpc": "2.0", "id": req["id"], "result": result})
        self._requests.pop(request_id, None)

    async def interrupt(self):
        if self.io.process and self.session_id:
            for req_id, req in list(self._requests.items()):
                result = ({"action": "cancel"} if req["method"] == "elicitation/create"
                          else {"outcome": {"outcome": "cancelled"}})
                await self.io.send({"jsonrpc": "2.0", "id": req["id"], "result": result})
                self._requests.pop(req_id, None)
            await self.io.send({"jsonrpc": "2.0", "method": "session/cancel",
                                "params": {"sessionId": self.session_id}})

    async def close(self):
        await self.io.close()
        self.session_id = None
        self._requests.clear()


BACKENDS = {
    "claude": ClaudeBackend,
    "codex": CodexBackend,
    "opencode": OpenCodeBackend,
    "hermes": HermesBackend,
}
