"""Serves the face page and pushes state to it over a websocket.

Messages to the page (JSON):
  {"type": "identity", "who": "default" | "claude" | "codex" | "opencode"}   ("default" is the chosen mascot)
  {"type": "voice", "state": "listening" | "speaking" | "idle"}
  {"type": "level", "value": 0..1}                       mouth follows real playback
  {"type": "said", "text": "...", "response_id": "..."} append to the bubble
  {"type": "assistant_heard", "text": "...", "response_id": "..."} cross out that reply's unheard ending
  {"type": "bubble", "text": "...", "links": [{"title", "url"}], "ask": {"job_id", "request_id"}}
                                                         replace the bubble; "ask" adds Allow / Deny buttons
                                                         (or {"action": "quit", "yes", "no"}: two labelled buttons)
  {"type": "files", "paths": [...]}                      files dropped on the window (native paths)
  {"type": "attached", "paths": [...], "kind": "file"|"shot"}   handed to the agent: swallow + context tray
  {"type": "paused"}                                     the voice agent paused itself: show it (the page answers "pause")
  {"type": "auth_status", "text": "..."}                  separate login status; never replaces a pending decision
Messages from the page:
  {"type": "open", "url": "..."}                          a link in the bubble was clicked
  {"type": "answer", "job_id", "request_id", "allow"}     the user clicked Allow or Deny
  {"type": "user", "text": "...", "paths": [...]}          the user typed or pasted text, with dropped files
  {"type": "forget", "path": "..."}                       the user removed a file from the context tray
  {"type": "pause"} / {"type": "resume"}                  from the right-click / Esc menu
  {"type": "quit", "confirm": bool}                       quit; confirm once the user agreed to stop running jobs
  {"type": "console"}                                     SHOW TERMINAL in the menu: open the current job's console
  {"type": "history"}                                     SHOW HISTORY in the menu: open the conversation window
POST /upload?name=<file>  (body = the file) stores a dropped file when the page runs in a plain browser
GET /console?job=<id>     a read-only console for one job; it polls
GET /activity?job=<id>&after=<next>  -> {"agent", "state", "cwd", "lines": [{"seq", "id", "append", "kind", "text", "tool", "delivery"?}],
                                          "next", "reset"?}   lines with a known id append to or replace that row
GET /history              the conversation window; it polls
GET /conversation?after=<next>  -> {"entries": [{"id", "t", "who": "you"|"typed"|"agent"|"event", "text", "heard_text"?}], "next", "paused"}
                                   the last entry comes again (a reply may still be growing); replace rows by id
                                   older corrected replies are replayed too; heard_text is what was actually spoken
"""

import json
import logging
import webbrowser
from pathlib import Path
from typing import Awaitable, Callable

from aiohttp import WSMsgType, web

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "face"


class FaceServer:
    def __init__(self, host: str = "127.0.0.1", port: int = 8770,
                 on_answer: Callable[[str, str, bool], Awaitable[None]] | None = None,
                 on_user: Callable[[str, list[str]], Awaitable[None]] | None = None,
                 on_forget: Callable[[str], Awaitable[None]] | None = None,
                 on_control: Callable[[dict], Awaitable[None]] | None = None,
                 on_activity: Callable[[str, int | None], Awaitable[dict]] | None = None,
                 on_conversation: Callable[[int | None], Awaitable[dict]] | None = None,
                 upload_dir: Path | None = None):
        self.host, self.port, self.on_answer, self.on_user, self.on_forget = host, port, on_answer, on_user, on_forget
        self.on_control = on_control
        self.on_activity = on_activity
        self.on_conversation = on_conversation
        self.upload_dir = upload_dir
        self.clients: set[web.WebSocketResponse] = set()
        self.last: dict[str, dict] = {}  # latest message per type, replayed to a page that (re)connects
        self.app = web.Application()
        self.app.router.add_get("/", lambda r: web.FileResponse(STATIC / "index.html"))
        self.app.router.add_get("/ws", self._ws)
        self.app.router.add_post("/upload", self._upload)
        self.app.router.add_get("/console", lambda r: web.FileResponse(STATIC / "console.html"))
        self.app.router.add_get("/activity", self._activity)
        self.app.router.add_get("/history", lambda r: web.FileResponse(STATIC / "history.html"))
        self.app.router.add_get("/conversation", self._conversation)
        self.app.router.add_static("/", STATIC)
        self._runner: web.AppRunner | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/"

    async def start(self) -> None:
        self._runner = web.AppRunner(self.app)
        await self._runner.setup()
        await web.TCPSite(self._runner, self.host, self.port).start()

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()

    async def send(self, **msg) -> None:
        if msg["type"] in ("identity", "voice", "bubble", "paused", "auth_status"):
            self.last[msg["type"]] = msg
        data = json.dumps(msg)
        for ws in list(self.clients):
            try:
                await ws.send_str(data)
            except ConnectionError:
                self.clients.discard(ws)

    async def _ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)
        self.clients.add(ws)
        for msg in self.last.values():
            await ws.send_str(json.dumps(msg))
        async for m in ws:
            if m.type == WSMsgType.TEXT:
                msg = json.loads(m.data)
                if msg.get("type") == "open" and msg.get("url"):
                    webbrowser.open(msg["url"])
                elif msg.get("type") == "answer" and self.on_answer:
                    await self.on_answer(msg["job_id"], msg["request_id"], bool(msg.get("allow")))
                elif msg.get("type") == "user" and self.on_user:
                    await self.on_user(str(msg.get("text", "")), [str(p) for p in msg.get("paths", [])])
                elif msg.get("type") == "forget" and self.on_forget and msg.get("path"):
                    await self.on_forget(str(msg["path"]))
                elif msg.get("type") in ("pause", "resume", "quit", "console", "history") and self.on_control:
                    await self.on_control(msg)
        self.clients.discard(ws)
        return ws

    async def _activity(self, request: web.Request) -> web.Response:
        """New lines of one job's activity, for the console page (read only)."""
        if self.on_activity is None or not request.query.get("job"):
            raise web.HTTPNotFound()
        after = request.query.get("after")  # an opaque cursor from the last reply's "next"
        try:
            data = await self.on_activity(request.query["job"], (int(after) if after.isdigit() else after) if after else None)
        except ValueError as e:  # unknown job
            return web.json_response({"error": str(e), "lines": []}, status=404)
        return web.json_response(data)

    async def _conversation(self, request: web.Request) -> web.Response:
        if self.on_conversation is None:
            raise web.HTTPNotFound()
        after = request.query.get("after", "")
        return web.json_response(await self.on_conversation(int(after) if after.isdigit() else None))

    async def _upload(self, request: web.Request) -> web.Response:
        """Keep a copy of a file dropped in a plain browser (which hides real paths) and return its path."""
        if self.upload_dir is None:
            raise web.HTTPNotFound()
        name = Path(request.query.get("name", "file")).name or "file"  # never a path from the page
        target = self.upload_dir / name
        n = 1
        while target.exists():
            target = self.upload_dir / f"{target.stem.split('-copy')[0]}-copy{n}{target.suffix}"
            n += 1
        with target.open("wb") as out:
            async for chunk in request.content.iter_chunked(1 << 16):
                out.write(chunk)
        return web.json_response({"path": str(target)})
