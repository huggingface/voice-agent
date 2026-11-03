"""Client for an OpenAI-Realtime-compatible voice endpoint (HF-voice / speech-to-speech).

Uses only the event subset speech-to-speech documents as tested:
in:  session.update, input_audio_buffer.append, conversation.item.create, response.create
out: speech start/stop, transcripts, audio deltas, tool calls, response.done
"""

import asyncio
import base64
import json
import logging
from collections import deque
from typing import Callable

import aiohttp

from .tools import Tools

log = logging.getLogger(__name__)

# The GA and beta Realtime APIs name a few events differently; accept both.
AUDIO_DELTA = {"response.output_audio.delta", "response.audio.delta"}
TRANSCRIPT_DELTA = {"response.output_audio_transcript.delta", "response.audio_transcript.delta"}


class RealtimeSession:
    """One long-lived voice conversation.

    on_audio(pcm16 bytes) plays assistant speech; on_event(kind, data) drives the face:
    kinds are "listening", "barge_in", "speaking", "said" (text delta), "heard" (user text), "idle".
    """

    def __init__(self, url: str, token: str | None, tools: Tools, instructions: str,
                 on_audio: Callable[[bytes], None], on_event: Callable[[str, object], None] = lambda k, d: None):
        self.url, self.token, self.tools, self.instructions = url, token, tools, instructions
        self.on_audio, self.on_event = on_audio, on_event
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.user_speaking = False
        self.responding = False
        self.pending_notes: deque[str] = deque()  # events waiting for a quiet moment
        self.tool_outputs_waiting = 0  # tool results sent but not yet answered with response.create
        self._tasks: set[asyncio.Task] = set()

    async def run(self) -> None:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        async with aiohttp.ClientSession() as http, http.ws_connect(self.url, headers=headers, heartbeat=20) as ws:
            self.ws = ws
            await self.send({"type": "session.update", "session": {
                "type": "realtime",
                "instructions": self.instructions,
                "tools": self.tools.schemas(),
                "audio": {"input": {"turn_detection": {"type": "server_vad", "interrupt_response": True}}},
            }})
            self.on_event("listening", None)
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    await self.handle(json.loads(msg.data))
                elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    break
        self.ws = None

    async def send(self, event: dict) -> None:
        if self.ws is not None and not self.ws.closed:
            await self.ws.send_str(json.dumps(event))

    async def send_audio(self, pcm16: bytes) -> None:
        await self.send({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm16).decode()})

    async def notify(self, text: str) -> None:
        """Tell the model about something that happened (e.g. a job finished) and let it speak.

        Waits until the user is not talking and no answer is playing, so it never cuts anyone off.
        """
        self.pending_notes.append(text)
        await self._flush()

    async def handle(self, ev: dict) -> None:
        t = ev.get("type", "")
        if t in AUDIO_DELTA:
            self.on_audio(base64.b64decode(ev["delta"]))
        elif t in TRANSCRIPT_DELTA:
            self.on_event("said", ev.get("delta", ""))
        elif t == "input_audio_buffer.speech_started":
            self.user_speaking = True
            self.on_event("barge_in", None)  # stop playback now; the server cancels the response
        elif t == "input_audio_buffer.speech_stopped":
            self.user_speaking = False
        elif t == "conversation.item.input_audio_transcription.completed":
            self.on_event("heard", ev.get("transcript", ""))
        elif t == "response.created":
            self.responding = True
            self.on_event("speaking", None)
        elif t == "response.function_call_arguments.done":
            task = asyncio.create_task(self._run_tool(ev["call_id"], ev["name"], ev.get("arguments", "{}")))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        elif t == "response.done":
            self.responding = False
            self.on_event("idle", None)
            await self._flush()
        elif t == "error":
            log.warning("realtime error: %s", ev.get("error"))

    async def _run_tool(self, call_id: str, name: str, arguments: str) -> None:
        result = await self.tools.call(name, arguments)
        await self.send({"type": "conversation.item.create", "item": {
            "type": "function_call_output", "call_id": call_id, "output": json.dumps(result)}})
        self.tool_outputs_waiting += 1
        await self._flush()

    async def _flush(self) -> None:
        """Ask for a new response once it is our turn: after tool results or queued notes."""
        if self.user_speaking or self.responding or self.ws is None:
            return
        while self.pending_notes:
            note = self.pending_notes.popleft()
            await self.send({"type": "conversation.item.create", "item": {
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": f"[background event, not said by the user] {note}"}]}})
            self.tool_outputs_waiting += 1
        if self.tool_outputs_waiting:
            self.tool_outputs_waiting = 0
            self.responding = True  # until response.created / response.done arrive
            await self.send({"type": "response.create"})
