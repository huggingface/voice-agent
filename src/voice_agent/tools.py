"""Tools the voice model can call.

Every tool returns quickly with a small JSON-able dict. Long work (a coding job)
is started in the background and reported later through `App.notify`.
"""

import inspect
import json
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

log = logging.getLogger(__name__)

Handler = Callable[..., dict | Awaitable[dict]]


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    handler: Handler

    def schema(self) -> dict:
        return {"type": "function", "name": self.name, "description": self.description, "parameters": self.parameters}


class Tools:
    def __init__(self):
        self._tools: dict[str, Tool] = {}

    def add(self, name: str, description: str, parameters: dict, handler: Handler) -> None:
        self._tools[name] = Tool(name, description, parameters, handler)

    def remove(self, name: str) -> None:
        self._tools.pop(name, None)

    def names(self) -> list[str]:
        return list(self._tools)

    def schemas(self) -> list[dict]:
        return [t.schema() for t in self._tools.values()]

    async def call(self, name: str, arguments: str | dict) -> dict:
        tool = self._tools.get(name)
        if tool is None:
            return {"error": f"unknown tool {name!r}"}
        try:
            args: dict[str, Any] = json.loads(arguments or "{}") if isinstance(arguments, str) else arguments
            result = tool.handler(**args)
            return await result if inspect.isawaitable(result) else result
        except Exception as e:  # the model should hear about failures, not crash the loop
            log.exception("tool %s failed", name)
            return {"error": f"{type(e).__name__}: {e}"}
