"""Local paths shared with coding jobs, including temporary screenshots."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import uuid
from pathlib import Path


# Retain screenshots until process exit: a coding job may read one after the
# screenshot tool has already returned. TemporaryDirectory cleans up at exit.
_screenshots: tempfile.TemporaryDirectory | None = None


def file_inputs(paths: list[str]) -> dict:
    """Validate native local paths without reading, copying or uploading files.

    Browser filenames alone are insufficient: the desktop drop handler must
    supply actual paths (pywebviewFullPath). Partial drops retain valid entries.
    """
    accepted, rejected = [], []
    for value in paths:
        try:
            if not isinstance(value, str) or not value:
                raise ValueError("Expected a local file path")
            path = Path(value).expanduser()
            if not path.is_absolute():
                raise ValueError("An absolute local path is required")
            path = path.resolve(strict=True)
            if not (path.is_file() or path.is_dir()):
                raise ValueError("Expected a file or folder")
            if str(path) not in accepted:
                accepted.append(str(path))
        except FileNotFoundError:
            rejected.append({"path": str(value), "reason": "File or folder does not exist"})
        except (OSError, RuntimeError, ValueError) as exc:
            rejected.append({"path": str(value), "reason": str(exc)})
    return {"paths": accepted, "rejected": rejected}


async def take_screenshot(region: bool = False) -> dict:
    """Capture the main Mac display, or let the user select a region.

    Returns the same local path shape as a drop. The host adds that path to
    the voice conversation; it does not send image bytes to the voice endpoint.
    macOS may require Screen Recording access for the launching terminal.
    """
    if sys.platform != "darwin":
        raise RuntimeError("Screenshot capture currently requires macOS")
    global _screenshots
    if _screenshots is None:
        _screenshots = tempfile.TemporaryDirectory(prefix="voice-agent-screenshots-")
    path = Path(_screenshots.name) / f"screen-{uuid.uuid4().hex}.png"
    command = ["/usr/sbin/screencapture", "-x", "-t", "png"]
    command.append("-i" if region else "-m")
    command.append(str(path))
    process = None
    keep = False
    try:
        process = await asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await process.communicate()
        if process.returncode:
            detail = stderr.decode(errors="replace").strip()[:300]
            if region and not detail:
                raise RuntimeError("Screenshot cancelled")
            raise RuntimeError("Screen capture failed. Check macOS Screen Recording permission."
                               + (f" {detail}" if detail else ""))
        if not path.is_file() or not path.stat().st_size:
            if region:
                raise RuntimeError("Screenshot cancelled")
            raise RuntimeError("No screenshot was created. Check macOS Screen Recording permission.")
        with path.open("rb") as image:
            if image.read(8) != b"\x89PNG\r\n\x1a\n":
                raise RuntimeError("Screen capture did not produce a PNG image")
        path.chmod(0o600)
        result = file_inputs([str(path)])
        if not result["paths"]:
            raise RuntimeError("Screenshot file is unavailable")
        keep = True
        return {"paths": result["paths"]}
    except asyncio.CancelledError:
        if process is not None and process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.wait(), timeout=3)
            except asyncio.TimeoutError:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
        raise
    finally:
        if not keep:
            path.unlink(missing_ok=True)
