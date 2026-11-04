"""Bounded, read-only console projection of the journal; never a voice queue consumer."""

import json
import re
import time
import uuid
from pathlib import Path

MAX_TEXT = 16000
WINDOW = 256 * 1024
# Strip terminal controls, including OSC hyperlinks, before rendering plain text.
CONTROL = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f]")


def plain(value) -> str:
    text = CONTROL.sub("", str(value))
    return text[:MAX_TEXT] + ("\n… [truncated]" if len(text) > MAX_TEXT else "")


def append_trace(root: Path, job_id: str, run_id: str, message: str, *,
                 stream: str = "output", entry_id: str | None = None,
                 append: bool = False, title: str = "", delivery: str | None = None) -> None:
    if stream not in {"you", "assistant", "tool", "output", "error"}:
        return
    event = {"type": "job_trace", "job_id": job_id, "run_id": run_id,
             "event_id": uuid.uuid4().hex, "entry_id": entry_id or uuid.uuid4().hex,
             "stream": stream, "message": plain(message), "title": plain(title)[:200],
             "append": bool(append), "timestamp": time.time()}
    if delivery is not None:
        event["delivery"] = delivery
    with (root / "events.jsonl").open("a", encoding="utf-8") as target:
        target.write(json.dumps(event, ensure_ascii=False) + "\n")


def read_trace(root: Path, job_id: str, after: int | None = None) -> dict:
    """Byte cursor over complete lines. Start at the recent tail, bounded per poll.

    A partial final line is retried next poll. Legacy request payloads and session
    IDs are deliberately excluded from this public text projection.
    """
    path = root / "events.jsonl"
    if not path.exists():
        return {"lines": [], "next": 0, "more": False}
    with path.open("rb") as source:
        size = source.seek(0, 2)
        reset = after is not None and after > size
        start = max(0, size - WINDOW) if after is None or reset else max(0, after)
        source.seek(start)
        if start:
            source.seek(start - 1)
            if source.read(1) != b"\n":
                # A tail window (or an old oversized line) can start mid-record.
                source.readline(WINDOW)
        lines = []
        end = min(size, source.tell() + WINDOW)
        cursor = source.tell()
        while source.tell() < end:
            pos = source.tell()
            line = source.readline(WINDOW)
            if not line.endswith(b"\n"):
                # Our trace lines fit in WINDOW. Skip oversized legacy records;
                # keep incomplete trailing writes for the next request.
                if len(line) == WINDOW and source.tell() < size:
                    cursor = source.tell()
                else:
                    cursor = pos
                break
            cursor = source.tell()
            try:
                event = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if event.get("job_id") != job_id or event.get("console_skip"):
                continue
            kind, run = event.get("type"), str(event.get("run_id", ""))
            if kind == "job_trace":
                stream = event.get("stream")
                if stream not in {"you", "assistant", "tool", "output", "error"}:
                    continue
                ident, title = event.get("entry_id", event.get("event_id")), event.get("title", "")
                stream = {"assistant": "message", "error": "output"}.get(stream, stream)
            elif kind == "job_progress":
                stream, ident, title = "status", event.get("event_id"), "Saved progress"
            elif kind in {"job_started", "job_waiting", "job_done", "job_failed"}:
                stream, ident, title = "ask" if kind == "job_waiting" else "status", event.get("event_id"), ""
            else:
                continue
            lines.append({"seq": cursor, "id": f"{run}:{ident}", "kind": stream,
                          "tool": plain(title)[:200], "text": plain(event.get("console_message", event.get("message", ""))),
                          "append": kind == "job_trace" and bool(event.get("append"))})
            if event.get("delivery") is not None:
                lines[-1]["delivery"] = event["delivery"]
        return {"lines": lines, "next": cursor, "more": cursor < size and cursor > start,
                "reset": reset}
