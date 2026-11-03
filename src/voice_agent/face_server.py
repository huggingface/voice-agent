"""Serves the face page and pushes state to it over a websocket.

Messages to the page (JSON):
  {"type": "identity", "who": "hf" | "claude" | "codex" | "opencode"}
  {"type": "voice", "state": "listening" | "speaking" | "idle"}
  {"type": "level", "value": 0..1}                       mouth follows real playback
  {"type": "said", "text": "..."}                        append to the bubble
  {"type": "bubble", "text": "...", "links": [{"title", "url"}]}   replace the bubble
Messages from the page:
  {"type": "open", "url": "..."}                          a link in the bubble was clicked
"""

import json
import logging
import webbrowser
from pathlib import Path

from aiohttp import WSMsgType, web

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "face"


class FaceServer:
    def __init__(self, host: str = "127.0.0.1", port: int = 8770):
        self.host, self.port = host, port
        self.clients: set[web.WebSocketResponse] = set()
        self.last: dict[str, dict] = {}  # latest message per type, replayed to a page that (re)connects
        self.app = web.Application()
        self.app.router.add_get("/", lambda r: web.FileResponse(STATIC / "index.html"))
        self.app.router.add_get("/ws", self._ws)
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
        if msg["type"] in ("identity", "voice", "bubble"):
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
        self.clients.discard(ws)
        return ws
