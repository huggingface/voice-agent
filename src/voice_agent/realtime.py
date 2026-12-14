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
from .auth import check_auth_status

log = logging.getLogger(__name__)

# The GA and beta Realtime APIs name a few events differently; accept both.
AUDIO_DELTA = {"response.output_audio.delta", "response.audio.delta"}
TRANSCRIPT_DELTA = {"response.output_audio_transcript.delta", "response.audio_transcript.delta"}
TRANSCRIPT_DONE = {"response.output_audio_transcript.done", "response.audio_transcript.done"}
HEARD_TEXT_PREFIX = "heard_text_"
USER_AGENT = "hf-voice-agent"


class RealtimeSession:
    """One long-lived voice conversation.

    on_audio(pcm16 bytes, item_id, content_index) plays assistant speech; on_event(kind, data) drives the face:
    Kinds include "reply_started" (response ID), "said" (text delta), "heard" (user text),
    "assistant_heard" (corrected reply), and voice states. "barge_in" must clear
    playback and return item truncations from Audio.clear(), or None when no player is attached.
    """

    def __init__(self, url: str, token: str | None, tools: Tools, instructions: str,
                 on_audio: Callable[[bytes, str, int], None], on_event: Callable[[str, object], object] = lambda k, d: None,
                 rate: int = 24000):
        self.url, self.token, self.tools, self.instructions = url, token, tools, instructions
        self.on_audio, self.on_event, self.rate = on_audio, on_event, rate
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.user_speaking = False
        self.responding = False
        self.pending_notes: deque[tuple] = deque()  # (text, on_delivered, still_relevant, from_user), waiting for a quiet moment
        self.tool_outputs_waiting = 0  # tool results sent but not yet answered with response.create
        self._tasks: set[asyncio.Task] = set()
        self._pending_tool_calls: set[str] = set()
        self._items: dict[str, dict] = {}  # recent assistant items, in speech order
        self._response_id = ""
        self._interrupted: deque[str] = deque(maxlen=128)
        self._playback_response_id = ""

    async def check_connection_status(self, response) -> None:
        check_auth_status(response.status, self.url)

    async def connect_url(self, http: aiohttp.ClientSession) -> tuple[str, dict]:
        """A ws(s)://…/v1/realtime URL is dialled directly. Any other URL is the hosted HF-voice
        load balancer: POST /session for a per-session compute URL, waiting in its queue if full."""
        headers = {"User-Agent": USER_AGENT}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.url.startswith(("ws://", "wss://")):
            return self.url, headers
        base = self.url.rstrip("/")
        lb_headers = {**headers, "X-Reachy-Mini-Authorization": headers.get("Authorization", ""),
                      "Content-Type": "application/json"}
        async with http.post(f"{base}/session", data="{}", headers=lb_headers) as r:
            await self.check_connection_status(r)
            grant = await r.json()
            if r.status != 200:
                raise ConnectionError(f"HF-voice session refused ({r.status}): {grant}")
        while grant.get("state") == "queued":  # poll until we reach the front
            await asyncio.sleep(2)
            async with http.get(f"{base}/queue/{grant['queue_id']}", headers=lb_headers) as r:
                await self.check_connection_status(r)
                grant = await r.json()
                if r.status != 200:
                    raise ConnectionError(f"HF-voice queue refused ({r.status}): {grant}")
        return grant["connect_url"], {"User-Agent": USER_AGENT}  # the connect URL carries its own short-lived token

    async def run(self) -> None:
        try:
            async with aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}) as http:
                url, headers = await self.connect_url(http)
                try:
                    async with http.ws_connect(url, headers=headers, heartbeat=20) as ws:
                        await self._converse(ws)
                except aiohttp.WSServerHandshakeError as e:
                    await self.check_connection_status(e)
                    raise
        finally:
            self.ws = None
            # Tool calls keep running: cancelling start_agent or continue_*_chat halfway (Pause closes the
            # socket) could half-send an instruction. A result that comes back after this session has
            # closed is dropped in _run_tool, so it never posts into a newly reconnected session.
            self._pending_tool_calls = set()
            self.tool_outputs_waiting = 0
            self.responding = False

    async def _converse(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self.ws = ws
        self.user_speaking = self.responding = False
        self.tool_outputs_waiting = 0
        self._items.clear()
        self._interrupted.clear()
        self._response_id = ""
        self._playback_response_id = ""
        await self.send({"type": "session.update", "session": {
            "type": "realtime",
            "instructions": self.instructions,
            "tools": self.tools.schemas(),
            "audio": {"input": {"format": {"type": "audio/pcm", "rate": self.rate},
                                "turn_detection": {"type": "server_vad", "interrupt_response": True}},
                      "output": {"format": {"type": "audio/pcm", "rate": self.rate}}},
        }})
        self.on_event("listening", None)
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                await self.handle(json.loads(msg.data))
            elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                break

    async def set_tools(self) -> None:
        """Send the current tool list to the open session; the server merges it and uses it from the next response."""
        await self.send({"type": "session.update", "session": {"type": "realtime", "tools": self.tools.schemas()}})

    async def send(self, event: dict) -> None:
        if self.ws is not None and not self.ws.closed:
            await self.ws.send_str(json.dumps(event))

    async def send_audio(self, pcm16: bytes) -> None:
        await self.send({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm16).decode()})

    async def notify(self, text: str, on_delivered: Callable[[], None] | None = None,
                     still_relevant: Callable[[], bool] = lambda: True, from_user: bool = False) -> None:
        """Tell the model about something that happened (e.g. a job finished) and let it speak.

        Waits until the user is not talking and no answer is playing, so it never cuts anyone off.
        on_delivered runs once the note has been handed to the model; a note whose still_relevant()
        is False by then (e.g. a permission question the user already answered) is dropped.
        from_user marks text the user typed or dropped, which goes in as their own words.
        """
        self.pending_notes.append((text, on_delivered, still_relevant, from_user))
        await self._flush()

    async def handle(self, ev: dict) -> None:
        t = ev.get("type", "")
        response_id = ev.get("response_id", self._response_id)
        if t in AUDIO_DELTA | TRANSCRIPT_DELTA | TRANSCRIPT_DONE and response_id in self._interrupted:
            return  # chunks already in flight must not refill a cleared speaker/bubble
        if t in AUDIO_DELTA:
            if not self._playback_response_id or response_id != self._playback_response_id:
                return
            self._remember_item(ev.get("item_id", ""), response_id)
            self.on_audio(base64.b64decode(ev["delta"]), ev.get("item_id", ""), ev.get("content_index", 0))
        elif t in TRANSCRIPT_DELTA:
            item = self._remember_item(ev.get("item_id", ""), response_id)
            delta = ev.get("delta", "")
            separator = " " if delta and not item["text"] and any(
                other is not item and other["response_id"] == response_id and other["text"]
                for other in self._items.values()) else ""
            item["text"] += delta
            self.on_event("said", separator + delta)
        elif t in TRANSCRIPT_DONE:
            self._remember_item(ev.get("item_id", ""), response_id)["text"] = ev.get("transcript", "")
        elif t == "response.output_item.added":
            item = ev.get("item", {})
            if item.get("role") == "assistant":
                self._remember_item(item.get("id", ""), response_id)
        elif t == "input_audio_buffer.speech_started":
            self.user_speaking = True
            if self._response_id:
                self._interrupted.append(self._response_id)
            self._playback_response_id = ""
            cuts = self.on_event("barge_in", None) or []  # atomically clear and snapshot speaker positions
            for cut in cuts:
                await self.send({"type": "conversation.item.truncate", **cut})
            # The server also trims text that was still being synthesised.
            # Read its authoritative copy after the playback corrections.
            responses = list(dict.fromkeys(item["response_id"] for item in self._items.values()))[-2:]
            request_ids = [cut["item_id"] for cut in cuts]
            for item_id, item in self._items.items():
                if item_id and item["response_id"] in responses:
                    request_ids.append(item_id)
            for item_id in dict.fromkeys(request_ids):
                await self.send({"type": "conversation.item.retrieve", "item_id": item_id,
                                 "event_id": HEARD_TEXT_PREFIX + item_id})
        elif t == "input_audio_buffer.speech_stopped":
            self.user_speaking = False
        elif t == "conversation.item.input_audio_transcription.completed":
            self.on_event("heard", ev.get("transcript", ""))
        elif t == "response.created":
            self.responding = True
            self._response_id = ev.get("response", {}).get("id", "")
            self._playback_response_id = self._response_id
            self.on_event("reply_started", self._response_id)
            self.on_event("speaking", None)
        elif t == "response.function_call_arguments.done":
            self._pending_tool_calls.add(ev["call_id"])
            task = asyncio.create_task(self._run_tool(ev["call_id"], ev["name"], ev.get("arguments", "{}"),
                                                      self.ws, self._pending_tool_calls))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        elif t == "response.done":
            self.responding = False
            if ev.get("response", {}).get("id", self._response_id) == self._playback_response_id:
                self._playback_response_id = ""
            self.on_event("idle", None)
            await self._flush()
        elif t == "conversation.item.retrieved":
            item = ev.get("item", {})
            if item.get("role") == "assistant" and item.get("status") == "incomplete":
                text = " ".join((part.get("transcript") or part.get("text") or "").strip()
                                for part in item.get("content", []))
                self._heard_text(item.get("id", ""), text.strip())
        elif t == "error":
            error = ev.get("error", {})
            event_id = error.get("event_id", "")
            if error.get("type") == "conversation_item_not_found" and event_id.startswith(HEARD_TEXT_PREFIX):
                self._heard_text(event_id[len(HEARD_TEXT_PREFIX):], "")
            else:
                log.warning("realtime error: %s", error)

    def _remember_item(self, item_id: str, response_id: str) -> dict:
        item = self._items.setdefault(item_id, {"response_id": response_id, "text": ""})
        while len(self._items) > 128:
            del self._items[next(iter(self._items))]
        return item

    def _heard_text(self, item_id: str, text: str) -> None:
        item = self._items.get(item_id)
        if item is None or item["text"].split() == text.split():
            return
        item["text"] = text
        reply = " ".join(i["text"] for i in self._items.values()
                         if i["response_id"] == item["response_id"] and i["text"])
        self.on_event("assistant_heard", {"response_id": item["response_id"], "text": reply})

    async def _run_tool(self, call_id: str, name: str, arguments: str, ws, pending_calls: set[str]) -> None:
        """The socket and pending-call set belong to the requesting session."""
        try:
            result = await self.tools.call(name, arguments)
            if self.ws is not ws or ws is None or ws.closed:
                log.info("tool %s finished after its voice session closed; result dropped", name)
                return
            await self.send({"type": "conversation.item.create", "item": {
                "type": "function_call_output", "call_id": call_id, "output": json.dumps(result)}})
            # A socket send can yield while run() disconnects and reconnects.
            # Only the session that received this output may count or flush it.
            if self.ws is not ws or ws.closed:
                return
            self.tool_outputs_waiting += 1
        finally:
            pending_calls.discard(call_id)
        await self._flush()

    async def _flush(self) -> None:
        """Ask for a new response once it is our turn: after tool results or queued notes."""
        if self.user_speaking or self.responding or self.ws is None or self._pending_tool_calls:
            return
        while self.pending_notes:
            note, on_delivered, still_relevant, from_user = self.pending_notes.popleft()
            if not still_relevant():
                continue
            text = note if from_user else f"[background event, not said by the user] {note}"
            await self.send({"type": "conversation.item.create", "item": {
                "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}})
            self.tool_outputs_waiting += 1
            if on_delivered:
                on_delivered()
        if self.tool_outputs_waiting:
            self.tool_outputs_waiting = 0
            self.responding = True  # until response.created / response.done arrive
            await self.send({"type": "response.create"})
