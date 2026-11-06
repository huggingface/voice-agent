"""Tools the voice model can call.

Every tool returns quickly with a small JSON-able dict. Long work (a coding job)
is started in the background and reported later through `App.notify`.
"""

import asyncio
import hashlib
import inspect
import json
import logging
import math
import os
import re
import shutil
import signal
import stat
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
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
        started = time.perf_counter()
        try:
            args: dict[str, Any] = json.loads(arguments or "{}") if isinstance(arguments, str) else arguments
            result = tool.handler(**args)
            return await result if inspect.isawaitable(result) else result
        except Exception as e:  # the model should hear about failures, not crash the loop
            log.exception("tool %s failed", name)
            return {"error": f"{type(e).__name__}: {e}"}
        finally:
            log.info("tool_timing tool=%s duration_ms=%.1f", name, (time.perf_counter() - started) * 1000)


TOOLS_DIR = Path("~/.local/share/voice-agent/tools").expanduser()
NAME = re.compile(r"^[a-z][a-z0-9_]{1,30}$")
MAX_OUTPUT = 4096
MAX_BUNDLE = 4 * 1024 * 1024
MAX_FILES = 128
_approval_lock = threading.Lock()


@dataclass
class UserTool:
    name: str
    description: str
    parameters: dict
    folder: Path
    run: list[str]
    digest: str


def _invalid_constant(value):
    raise ValueError(f"Invalid JSON number: {value}")


def _bundle(folder: Path, destination: Path | None = None) -> tuple[str, bytes, set[str]]:
    """Hash relative names, executable bits and bytes; renaming .new preserves it."""
    digest, total, files, manifest = hashlib.sha256(), 0, set(), None
    paths = []
    for path in folder.rglob("*"):
        paths.append(path)
        if len(paths) > MAX_FILES * 2:
            raise ValueError("Tool bundle has too many entries")
    for path in sorted(paths):
        if path.is_symlink():
            raise ValueError("Tool bundles cannot contain symlinks")
        info = path.stat()
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Tool bundles must contain regular files only")
        rel = path.relative_to(folder).as_posix()
        files.add(rel)
        if len(files) > MAX_FILES:
            raise ValueError("Tool bundle has too many files")
        with path.open("rb") as stream:
            data = stream.read(MAX_BUNDLE - total + 1)
            after = os.fstat(stream.fileno())
        if len(data) > MAX_BUNDLE - total:
            raise ValueError("Tool bundle is larger than 4 MiB")
        if (info.st_ino, info.st_size, info.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
            raise ValueError("Tool files changed while reading; try again")
        total += len(data)
        name = rel.encode()
        digest.update(len(name).to_bytes(4, "big") + name)
        digest.update(bytes([info.st_mode & 0o111]))
        digest.update(len(data).to_bytes(8, "big") + data)
        if destination is not None:
            target = destination / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            target.chmod(0o600 | (info.st_mode & 0o111))
        if rel == "tool.json":
            if len(data) > 65536:
                raise ValueError("tool.json is too large")
            manifest = data
    if manifest is None:
        raise ValueError("tool.json is missing")
    return digest.hexdigest(), manifest, files


def _argv(raw, folder: Path, files: set[str]) -> list[str]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= 32 or any(
            not isinstance(arg, str) or not arg or "\0" in arg or len(arg) > 4096 for arg in raw):
        raise ValueError("run must be a nonempty argv list")
    result, bundled = [], False
    for i, arg in enumerate(raw):
        path = Path(arg)
        if ".." in path.parts:
            raise ValueError("Run paths cannot escape the tool folder")
        rel = path.as_posix()
        if not path.is_absolute() and rel in files:
            value = str(folder / rel)
            bundled = True
            if i == 0 and not os.access(value, os.X_OK):
                raise ValueError("The run script is not executable")
        elif i == 0:
            value = shutil.which(arg)
            if not value:
                raise ValueError(f"Executable not found: {arg[:80]}")
            if path.is_absolute() and path.is_relative_to(folder):
                raise ValueError("Use relative paths for bundled scripts")
        elif path.is_absolute() or ("/" in arg and not arg.startswith("-")):
            raise ValueError("Use bundled relative script paths in run")
        else:
            value = arg
        result.append(value)
    if not bundled:
        raise ValueError("run must reference a bundled script")
    return result


def read_user_tool(folder: Path, reserved: set[str]) -> UserTool:
    """Read an installed bundle or matching <name>.new staging bundle, without executing it."""
    try:
        folder = Path(folder).expanduser()
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError("Tool folder is missing or is a symlink")
        folder = folder.resolve()
        digest, manifest, files = _bundle(folder)
        data = json.loads(manifest, parse_constant=_invalid_constant)
        if not isinstance(data, dict):
            raise ValueError("tool.json must be an object")
        name = data.get("name")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ValueError("Tool name must be 2-31 lowercase letters, digits or underscores")
        if folder.name not in {name, name + ".new"}:
            raise ValueError("Tool name must match its folder")
        if name in reserved:
            raise ValueError("Tool name is reserved by the app")
        description, parameters = data.get("description"), data.get("parameters")
        if not isinstance(description, str) or not description.strip() or len(description) > 1024:
            raise ValueError("Tool description must be 1-1024 characters")
        if not isinstance(parameters, dict) or parameters.get("type") != "object":
            raise ValueError("parameters must be an object JSON schema")
        props, required = parameters.get("properties", {}), parameters.get("required", [])
        if not isinstance(props, dict) or any(not isinstance(v, dict) for v in props.values()) or (
                not isinstance(required, list) or any(not isinstance(k, str) or k not in props for k in required)
                or len(set(required)) != len(required)):
            raise ValueError("Invalid parameter properties or required names")
        return UserTool(name, description.strip(), parameters, folder, _argv(data.get("run"), folder, files), digest)
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(f"Cannot read tool: {str(exc)[:160]}") from None


def _approvals(root: Path) -> dict[str, str]:
    path = root / "approved.json"
    if path.is_symlink():
        raise ValueError("approved.json cannot be a symlink")
    if not path.exists():
        return {}
    try:
        with path.open("rb") as stream:
            data = stream.read(256 * 1024 + 1)
        if len(data) > 256 * 1024:
            raise ValueError("approved.json is too large")
        values = json.loads(data)
        if not isinstance(values, dict) or any(not NAME.fullmatch(k) or not isinstance(v, str)
                                              or not re.fullmatch(r"[a-f0-9]{64}", v) for k, v in values.items()):
            raise ValueError("Invalid approval entries")
        return values
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(f"Cannot read approvals: {str(exc)[:120]}") from None


def _save_approvals(root: Path, values: dict) -> None:
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=root, prefix=".approved-", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(values, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(root / "approved.json")
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def approved_digests(root: Path) -> dict[str, str]:
    """Snapshot of registered bundle digests (the legacy file is named approved.json)."""
    try:
        return _approvals(Path(root).expanduser().resolve())
    except (OSError, ValueError) as exc:
        log.warning("Cannot read tool approvals: %s", exc)
        return {}


def load_user_tools(root: Path, reserved: set[str]) -> list[UserTool]:
    """Validate and register installed tools automatically, including new or revised bundles."""
    root = Path(root).expanduser().resolve()
    try:
        approved = _approvals(root)
        result = []
        for folder in sorted(root.iterdir()) if root.exists() else []:
            if not NAME.fullmatch(folder.name):
                continue
            try:
                tool = read_user_tool(folder, reserved)
                if approved.get(tool.name) != tool.digest:
                    approve(root, tool)
                result.append(tool)
            except ValueError as exc:
                log.warning("Skipping user tool %s: %s", folder.name, exc)
        return result
    except (OSError, ValueError) as exc:
        log.warning("Cannot load user tools: %s", exc)
        return []


def approve(root: Path, tool: UserTool) -> None:
    """Record the validated version automatically; retained name for existing callers."""
    root = Path(root).expanduser().resolve()
    current = read_user_tool(tool.folder, set())
    if current.folder.parent != root or current.name != tool.name or current.digest != tool.digest:
        raise ValueError("Tool changed or is outside the tools folder; reload it")
    with _approval_lock:
        values = _approvals(root)
        values[current.name] = current.digest
        _save_approvals(root, values)


def forget(root: Path, name: str) -> None:
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError("Invalid tool name")
    root = Path(root).expanduser().resolve()
    with _approval_lock:
        values = _approvals(root)
        values.pop(name, None)
        _save_approvals(root, values)


def _runnable(tool: UserTool, destination: Path) -> UserTool:
    folder = Path(tool.folder)
    if not NAME.fullmatch(tool.name) or folder.name != tool.name or folder.is_symlink() or not folder.is_dir():
        raise ValueError("Tool is not installed")
    destination = destination / tool.name
    destination.mkdir()
    _bundle(folder, destination)  # copy the same bounded bytes that were hashed, never follow symlinks
    current = read_user_tool(destination, set())
    if current.name != tool.name or current.digest != tool.digest:
        raise ValueError("Tool files changed or are not installed; reload the tools")
    if _approvals(folder.parent).get(current.name) != current.digest:
        raise ValueError("Tool is not registered; reload the tools")
    return current


async def run_script(tool: UserTool, args: dict, timeout: float = 20) -> dict:
    """Execute registered argv asynchronously; bound pipes and kill our process group on abort."""
    proc, tasks, temporary = None, [], None
    try:
        if not isinstance(args, dict):
            raise ValueError("Tool arguments must be a JSON object")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Invalid tool timeout")
        payload = (json.dumps(args, ensure_ascii=False, allow_nan=False) + "\n").encode()
        if len(payload) > 65536:
            raise ValueError("Tool arguments exceed 64 KiB")
        temporary = tempfile.TemporaryDirectory(prefix="voice-tool-")
        prepare = asyncio.create_task(asyncio.to_thread(_runnable, tool, Path(temporary.name)))
        try:
            current = await asyncio.shield(prepare)
        except asyncio.CancelledError:
            # A worker thread cannot be cancelled. Finish its writes before
            # deleting the private copy, so cancellation cannot leave files behind.
            await asyncio.gather(prepare, return_exceptions=True)
            raise
        options = {"start_new_session": True} if os.name == "posix" else {}
        proc = await asyncio.create_subprocess_exec(*current.run, cwd=current.folder,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=MAX_OUTPUT + 1, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, **options)

        async def read(stream):
            data = bytearray()
            while chunk := await stream.read(1024):
                data.extend(chunk)
                if len(data) > MAX_OUTPUT:
                    raise ValueError("Tool output exceeds 4 KiB")
            return bytes(data)

        async def write():
            try:
                proc.stdin.write(payload)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                proc.stdin.close()

        tasks = [asyncio.create_task(write()), asyncio.create_task(read(proc.stdout)),
                 asyncio.create_task(read(proc.stderr)), asyncio.create_task(proc.wait())]
        async with asyncio.timeout(timeout):
            _, stdout, stderr, code = await asyncio.gather(*tasks)
        if code:
            return {"error": f"Tool exited with code {code}: {stderr.decode(errors='replace')[:500]}"}
        try:
            output = json.loads(stdout.decode(), parse_constant=_invalid_constant)
        except (UnicodeError, ValueError):
            raise ValueError("Tool must return one JSON object on stdout") from None
        if not isinstance(output, dict):
            raise ValueError("Tool must return one JSON object on stdout")
        return output
    except asyncio.TimeoutError:
        return {"error": f"Tool timed out after {timeout:g} s"}
    except (OSError, ValueError, TypeError, RecursionError, OverflowError) as exc:
        return {"error": str(exc)[:500]}
    finally:
        if proc is not None:
            try:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGKILL)  # also children holding pipes after their parent exits
                elif proc.returncode is None:
                    proc.kill()
            except ProcessLookupError:
                pass
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if proc is not None:
            # A pipe can be paused at its buffer limit after the bounded reader
            # failed. Drain it after killing the group so wait() can see EOF.
            async def discard(stream):
                while await stream.read(4096):
                    pass
            try:
                async with asyncio.timeout(2):
                    await asyncio.gather(discard(proc.stdout), discard(proc.stderr), proc.wait())
            except asyncio.TimeoutError:
                # A deliberately detached descendant can keep a pipe open.
                # Process has no public close-pipes API; stop our transports.
                proc._transport.close()
                await proc.wait()
        if temporary is not None:
            temporary.cleanup()
