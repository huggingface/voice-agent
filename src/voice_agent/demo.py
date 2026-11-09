"""Demo mode: a director (a script, or a Claude session) plays the user, and the app keeps a timeline.

    voice-agent --demo demos/out

The real microphone is off. The director speaks for the user through a local HTTP API on the face
server (127.0.0.1 only, and only with --demo):

  POST /demo/say            body = a WAV file (PCM16 or float, any rate, mono or stereo)
                            plays it through the speakers and streams it to the voice session as
                            the microphone, at real-time pace, then a second of silence so the
                            server hears the end of the turn. Returns when it has been sent.
  GET  /demo/wait?for=turn|job&timeout=<s>   (returns early, with a note, when a job asks for permission)
                            turn: until the agent has answered and gone quiet (no response, tool call,
                            queued note or playback for `settle` seconds).
                            job: until no coding job is running, then until the turn that announces
                            it is over. Returns the state below, plus "waited" and "timed_out".
  GET  /demo/state?after=<next>
                            {"entries": [...history...], "next", "jobs": [...], "asking": bubble|null,
                             "voice": {...}}
  POST /demo/answer         {"allow": true|false} answers the permission request in the bubble, as
                            the user's click would (the director can't click). Never the voice model.
  POST /demo/mark           {"kind": "...", ...} adds a line to the timeline: {"kind": "drop", "start",
                            "end"} cuts a failed take (times as /demo/say returned them),
                            {"kind": "keep", "start", "end"} keeps a quiet part (see scripts/demo/trim.py).

timeline.jsonl in the demo folder has one JSON object per line, each with "t" (time.time()):
say (start, end, text, wav), agent (start, end: estimated playback), heard (transcript), job (type,
job_id, agent) and the director's marks. scripts/demo/trim.py cuts the recording's pauses with it.
"""

import asyncio
import io
import json
import time
import wave
from pathlib import Path

import numpy as np
from aiohttp import web

CHUNK_S = 0.02  # how much audio each input_audio_buffer.append carries while "speaking"
TAIL_S = 1.0  # silence after a line, so server VAD hears the turn end
GAP_S = 0.5  # agent audio arriving within this of the last chunk's end continues the same stretch


def read_wav(data: bytes, rate: int) -> bytes:
    """PCM16 mono at ``rate`` from a WAV file's bytes. Accepts 16-bit integer or 32-bit float samples."""
    f = io.BytesIO(data)
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("not a WAV file")
    f.seek(12)
    fmt = channels = src_rate = bits = None
    samples = None
    while True:
        head = f.read(8)
        if len(head) < 8:
            break
        cid, size = head[:4], int.from_bytes(head[4:], "little")
        body = f.read(size + (size & 1))[:size]
        if cid == b"fmt ":
            fmt, channels, src_rate = (int.from_bytes(body[i:j], "little") for i, j in ((0, 2), (2, 4), (4, 8)))
            bits = int.from_bytes(body[14:16], "little")
            if fmt == 0xFFFE and len(body) >= 26:  # WAVE_FORMAT_EXTENSIBLE: the real format is in the subformat
                fmt = int.from_bytes(body[24:26], "little")
        elif cid == b"data":
            if fmt == 1 and bits == 16:
                samples = np.frombuffer(body, "<i2").astype(np.float32) / 32768
            elif fmt == 3 and bits == 32:
                samples = np.frombuffer(body, "<f4").astype(np.float32)
            else:
                raise ValueError(f"unsupported WAV format {fmt}, {bits} bits: use 16-bit PCM or 32-bit float")
    if samples is None or not channels:
        raise ValueError("WAV file has no audio")
    samples = samples[: len(samples) // channels * channels].reshape(-1, channels).mean(axis=1)
    if src_rate != rate and len(samples):
        n = max(1, round(len(samples) * rate / src_rate))
        samples = np.interp(np.linspace(0, len(samples) - 1, n), np.arange(len(samples)), samples)
    return np.clip(np.round(samples * 32768), -32768, 32767).astype(np.int16).tobytes()


def wav_bytes(pcm16: bytes, rate: int) -> bytes:
    f = io.BytesIO()
    with wave.open(f, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm16)
    return f.getvalue()


class Demo:
    def __init__(self, app, folder: Path, settle: float = 1.5):
        self.app, self.folder, self.settle = app, Path(folder), settle
        self.folder.mkdir(parents=True, exist_ok=True)
        self.timeline = self.folder / "timeline.jsonl"
        self._said_at = 0.0  # when the last line finished; a turn starts after it
        self._replied_at = 0.0  # when the agent last started a response
        self._agent: list[float] | None = None  # [start, end] of the agent audio stretch being played
        self._lock = asyncio.Lock()  # one line at a time
        self.lines = 0

    # --- the timeline ---------------------------------------------------------
    def log(self, kind: str, **fields) -> None:
        with self.timeline.open("a") as f:
            f.write(json.dumps({"t": round(time.time(), 3), "kind": kind, **fields}) + "\n")

    def agent_audio(self, nbytes: int) -> None:
        """A chunk of the agent's voice was queued: extend the stretch being played, or start one."""
        now, dur = time.time(), nbytes / 2 / self.app.rate
        if self._agent is not None and now <= self._agent[1] + GAP_S:
            self._agent[1] = max(self._agent[1], now) + dur
            return
        self._close_agent()
        self._agent = [now, now + dur]

    def agent_cut(self) -> None:
        """Barge-in: what was still queued is never heard."""
        if self._agent is not None:
            self._agent[1] = min(self._agent[1], time.time())
        self._close_agent()

    def _close_agent(self) -> None:
        if self._agent is not None:
            start, end = self._agent
            self._agent = None
            self.log("agent", start=round(start, 3), end=round(end, 3))

    def voice_event(self, kind: str, data) -> None:
        if kind == "speaking":
            self._replied_at = time.time()
        elif kind == "heard" and data:
            self.log("heard", text=data)
        elif kind == "barge_in":
            self.agent_cut()

    def job_event(self, ev: dict) -> None:
        if ev.get("type") in ("job_started", "job_waiting", "job_done", "job_failed"):
            self.log("job", type=ev["type"], job_id=ev.get("job_id"), agent=ev.get("agent"))

    # --- what the director calls ---------------------------------------------------
    async def say(self, pcm16: bytes, text: str = "", wav: str = "") -> dict:
        session, audio = self.app.session, self.app.audio
        if session.ws is None or session.ws.closed:
            raise ConnectionError("the voice session is not connected yet")
        async with self._lock:
            rate = self.app.rate
            step = int(rate * CHUNK_S) * 2
            start = time.time()
            if audio is not None:
                audio.play_user(pcm16)
            t0 = time.monotonic()
            silence = b"\0" * int(rate * TAIL_S) * 2
            for i, offset in enumerate(range(0, len(pcm16) + len(silence), step)):
                chunk = (pcm16 + silence)[offset:offset + step]
                await session.send_audio(chunk)
                await asyncio.sleep(max(0.0, t0 + (i + 1) * CHUNK_S - time.monotonic()))  # real-time pace
            end = start + len(pcm16) / 2 / rate
            self._said_at = time.time()
            self.lines += 1
            self.log("say", start=round(start, 3), end=round(end, 3), text=text, wav=wav, line=self.lines)
            return {"said": text, "seconds": round(end - start, 2), "line": self.lines,
                    "start": round(start, 3), "end": round(end, 3)}

    def quiet(self) -> bool:
        s, audio = self.app.session, self.app.audio
        return not (s.responding or s.user_speaking or s.pending_notes or s.tool_outputs_waiting or s._tasks
                    or (audio is not None and audio.busy))

    async def wait(self, until: str = "turn", timeout: float = 300.0, start_timeout: float = 15.0) -> dict:
        """Block until the agent's turn (or the running jobs, then the turn announcing them) is over.

        start_timeout bounds the wait for that turn to begin: a line nobody answers returns with a note.
        """
        t0 = time.monotonic()
        deadline = t0 + timeout
        timed_out = False
        if until == "job":
            while await self._running_jobs():
                if self.asking():  # the job needs a click: the director answers, then waits again
                    return {**await self.state(), "waited": round(time.monotonic() - t0, 1), "timed_out": False,
                            "note": "a job is asking for permission: POST /demo/answer"}
                if time.monotonic() > deadline:
                    timed_out = True
                    break
                await asyncio.sleep(0.5)
            # The job's news is announced once the agent is quiet; give that a moment to start.
            replied, start_by = self._replied_at, min(deadline, time.monotonic() + start_timeout)
            while not timed_out and self._replied_at == replied and self.quiet() and time.monotonic() < start_by:
                await asyncio.sleep(0.2)
        else:
            # The reply to the last line has to start first: VAD and the model take a moment.
            while self._replied_at < self._said_at and self.quiet():
                if time.monotonic() > min(deadline, t0 + start_timeout):
                    return {**await self.state(), "waited": round(time.monotonic() - t0, 1), "timed_out": True,
                            "note": "no reply started after the last line"}
                await asyncio.sleep(0.1)
        quiet_since = None
        while not timed_out:
            if self.quiet():
                quiet_since = quiet_since or time.monotonic()
                if time.monotonic() - quiet_since >= self.settle:
                    break
            else:
                quiet_since = None
            if time.monotonic() > deadline:
                timed_out = True
                break
            await asyncio.sleep(0.1)
        self._close_agent()
        return {**await self.state(), "waited": round(time.monotonic() - t0, 1), "timed_out": timed_out}

    def asking(self) -> dict | None:
        """The permission request shown in the bubble, if one is waiting for a click."""
        ask = (self.app.face.last.get("bubble") or {}).get("ask") or {}
        return self.app.face.last["bubble"] if "request_id" in ask else None

    async def _running_jobs(self) -> list[dict]:
        from .app import ACTIVE
        if self.app.jobs is None:
            return []
        return [j for j in (await self.app.jobs.get_status()).get("jobs", []) if j.get("state") in ACTIVE]

    async def state(self, after: int | None = None) -> dict:
        history = self.app.history
        start = len(history) - 10 if after is None else after
        jobs = (await self.app.jobs.get_status()).get("jobs", []) if self.app.jobs is not None else []
        s = self.app.session
        return {"entries": history[max(0, start):], "next": len(history), "jobs": jobs, "asking": self.asking(),
                "voice": {"connected": s.ws is not None and not s.ws.closed, "responding": s.responding,
                          "playing": bool(self.app.audio and self.app.audio.busy), "quiet": self.quiet()}}

    async def answer(self, allow: bool) -> dict:
        """Click ALLOW or DENY on the permission request in the bubble, if there is one."""
        bubble = self.asking()
        if bubble is None:
            return {"error": "no permission request is waiting"}
        ask = bubble["ask"]
        await self.app._answer(ask["job_id"], ask["request_id"], allow)
        self.log("answer", allow=allow, job_id=ask["job_id"])
        return {"answered": "allow" if allow else "deny", "job_id": ask["job_id"]}

    def mark(self, fields: dict) -> dict:
        kind = str(fields.pop("kind", "") or "mark")
        self._close_agent()
        self.log(kind, **fields)
        return {"marked": kind}

    # --- HTTP -----------------------------------------------------------------
    def routes(self) -> list[web.RouteDef]:
        async def say(request: web.Request) -> web.Response:
            try:
                pcm = read_wav(await request.read(), self.app.rate)
            except ValueError as e:
                return web.json_response({"error": str(e)}, status=400)
            try:
                result = await self.say(pcm, request.query.get("text", ""), request.query.get("wav", ""))
            except ConnectionError as e:
                return web.json_response({"error": str(e)}, status=409)
            return web.json_response(result)

        async def wait(request: web.Request) -> web.Response:
            until = request.query.get("for", "turn")
            if until not in ("turn", "job"):
                return web.json_response({"error": "for must be turn or job"}, status=400)
            return web.json_response(await self.wait(until, float(request.query.get("timeout", 300))))

        async def state(request: web.Request) -> web.Response:
            after = request.query.get("after", "")
            return web.json_response(await self.state(int(after) if after.isdigit() else None))

        async def mark(request: web.Request) -> web.Response:
            fields = await request.json() if request.can_read_body else {}
            return web.json_response(self.mark(dict(fields)))

        async def answer(request: web.Request) -> web.Response:
            result = await self.answer(bool((await request.json()).get("allow")))
            return web.json_response(result, status=409 if "error" in result else 200)

        return [web.post("/demo/say", say), web.get("/demo/wait", wait), web.get("/demo/state", state),
                web.post("/demo/answer", answer), web.post("/demo/mark", mark)]
