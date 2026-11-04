"""A local activity viewer with a per-launch capability, separate from the face."""

import secrets
from pathlib import Path
from urllib.parse import quote

from aiohttp import web

PAGE = Path(__file__).with_name("console.html")
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
           "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                                      "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; "
                                      "base-uri 'none'; form-action 'none'"}


class ActivityConsole:
    def __init__(self, app: web.Application, read):
        self.read = read
        self._key = secrets.token_urlsafe(24)
        app.router.add_get("/console/{job_id}", self.page)
        app.router.add_get("/console/{job_id}/data", self.data)

    def url(self, base: str, job_id: str) -> str:
        return f"{base.rstrip('/')}/console/{quote(job_id, safe='')}?key={self._key}"

    def _check(self, request):
        if self.read is None or not secrets.compare_digest(request.query.get("key", "").encode(), self._key.encode()):
            raise web.HTTPUnauthorized(headers={"Cache-Control": "no-store"})

    async def page(self, request):
        self._check(request)
        return web.FileResponse(PAGE, headers=HEADERS)

    async def data(self, request):
        self._check(request)
        try:
            value = request.query.get("after")
            after = int(value) if value is not None else None
            if after is not None and after < 0:
                raise ValueError("Cursor must be nonnegative")
        except ValueError:
            raise web.HTTPBadRequest(text="Invalid cursor") from None
        try:
            data = await self.read(request.match_info["job_id"], after)
        except ValueError:
            raise web.HTTPNotFound(text="Unknown job") from None
        return web.json_response(data, headers=HEADERS)
