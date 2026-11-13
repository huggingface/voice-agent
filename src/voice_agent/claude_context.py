"""Read Claude Desktop's Code sessions without starting a model or resuming a CLI.

Desktop IDs (local_…) and transcript/CLI UUIDs are deliberately kept distinct.
The metadata and registry are private formats: unknown/missing live state stays unknown.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlencode
import uuid

from .jobs.backends import _public_text
from .work_context import WorkContext, chat_summary, links, public_turn

LOCAL_ID = re.compile(r"local_[A-Za-z0-9-]{1,64}\Z")
FIRST_TYPE = re.compile(rb'"type"\s*:\s*"([^"]+)"')


def chat_url(session_id):
    if not LOCAL_ID.fullmatch(session_id):
        raise ValueError("Provide a Claude desktop Code chat ID")
    return "claude://code/continue?" + urlencode({"session": session_id})


def timestamp(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def public_input(record):
    is_peer = (record.get("origin") or {}).get("kind") == "peer"
    if (record.get("isMeta") and not is_peer) or record.get("isCompactSummary"):
        return ""
    if record.get("type") == "user":
        return _public_text((record.get("message") or {}).get("content"))
    attachment = record.get("attachment") or {}
    if attachment.get("type") == "queued_command":
        return _public_text(attachment.get("prompt") or attachment.get("content"))
    return ""


class ClaudeDesktopStore:
    def __init__(self, desktop_root=None, config_root=None):
        self.desktop_root = Path(desktop_root or Path.home() / "Library/Application Support/Claude/claude-code-sessions")
        self.config_root = Path(config_root or os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude")).expanduser()

    def sessions(self):
        found = {}
        for path in self.desktop_root.rglob("local_*.json"):
            try:
                data = json.loads(path.read_text())
                sid = data.get("sessionId", "")
                if not LOCAL_ID.fullmatch(sid) or path.stem != sid:
                    continue
                if sid not in found or data.get("lastActivityAt", 0) > found[sid].get("lastActivityAt", 0):
                    found[sid] = data
            except (OSError, ValueError, AttributeError):
                continue  # A concurrent app write should not break the other chats.
        return sorted(found.values(), key=lambda d: (d.get("lastActivityAt", 0), d["sessionId"]), reverse=True)

    def get(self, session_id):
        chat_url(session_id)  # Validate before touching paths.
        result = next((s for s in self.sessions() if s["sessionId"] == session_id), None)
        if result is None:
            raise ValueError("This Claude desktop Code chat is unavailable")
        return result

    @staticmethod
    def metadata(session):
        return {"id": session["sessionId"], "name": session.get("title") or "Claude Code chat",
                "cwd": session.get("cwd"), "project": Path(session.get("originCwd") or session.get("cwd") or ".").name,
                "updatedAt": session.get("lastActivityAt", 0) / 1000,
                "chat_url": chat_url(session["sessionId"]), "desktop_metadata": session}

    def transcript(self, session):
        sid = session.get("cliSessionId")
        if not sid:
            return None
        uuid.UUID(sid)  # No path components or wildcard injection.
        return next((self.config_root / "projects").glob("*/" + sid + ".jsonl"), None)

    def records(self, session):
        path = self.transcript(session)
        if path is None:
            return []
        result = []
        with path.open("rb") as stream:
            for line in stream:
                # API request blobs can be very large. They are neither public
                # conversation messages nor ancestors needed for the chain.
                kind = FIRST_TYPE.search(line[:1024])
                if kind and kind[1] in {b"api-request", b"api-request-blob", b"api-request-shape"}:
                    continue
                try:
                    row = json.loads(line)
                    if (isinstance(row, dict) and row.get("uuid") and not row.get("isSidechain")
                            and row.get("type") in {"user", "assistant", "attachment", "system", "progress"}):
                        result.append(row)
                except ValueError:
                    continue  # Ignore a partial final append; next read retries it.
        return result

    @staticmethod
    def conversation(records):
        """Follow the current branch, excluding abandoned/retried responses."""
        by_id = {r["uuid"]: r for r in records}
        leaf = next((r for r in reversed(records) if r.get("type") in {"user", "assistant"}
                     or public_input(r)), None)
        chain, seen = [], set()
        while leaf and leaf["uuid"] not in seen:
            seen.add(leaf["uuid"])
            chain.append(leaf)
            leaf = by_id.get(leaf.get("parentUuid"))
        return list(reversed(chain))

    def live(self, session):
        """PID liveness plus exact desktop and CLI IDs; never target a title/cwd match."""
        for path in (self.config_root / "sessions").glob("*.json"):
            try:
                peer = json.loads(path.read_text())
                if (peer.get("entrypoint") != "claude-desktop" or peer.get("hostSessionId") != session["sessionId"]
                        or peer.get("sessionId") != session.get("cliSessionId") or peer.get("peerProtocol") != 1):
                    continue
                pid = peer.get("pid")
                if not isinstance(pid, int) or pid <= 0 or path.stem != str(pid):
                    continue
                os.kill(pid, 0)  # Check only; never signal a user-owned session.
                sock = Path(peer["messagingSocketPath"])
                info = sock.lstat()
                if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                    continue
                return peer
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return None


def conversation_turns(records):
    result, turn = [], None
    for row in ClaudeDesktopStore.conversation(records):
        user_text = public_input(row)
        if user_text:
            turn = {"id": row["uuid"], "status": "unknown", "startedAt": timestamp(row.get("timestamp")), "items": []}
            result.append(turn)
            turn["items"].append({"type": "userMessage", "id": row["uuid"], "content": user_text})
        if row.get("type") != "assistant":
            continue
        message = row.get("message") or {}
        text = _public_text(message.get("content"))
        if turn is None:
            turn = {"id": row["uuid"], "status": "unknown", "startedAt": timestamp(row.get("timestamp")), "items": []}
            result.append(turn)
        if text:
            turn["items"].append({"type": "agentMessage", "id": row["uuid"], "text": text,
                                 "phase": "final_answer" if message.get("stop_reason") == "end_turn" else "commentary"})
        if message.get("stop_reason") == "end_turn":
            turn.update(status="completed", completedAt=timestamp(row.get("timestamp")))
        elif message.get("stop_reason") in {"max_tokens", "refusal"} or row.get("isApiErrorMessage"):
            turn.update(status="failed", completedAt=timestamp(row.get("timestamp")))
        elif message.get("stop_reason") == "tool_use":
            turn["status"] = "unknown"
    return result


class ClaudeSavedChats:
    def __init__(self, store):
        self.store = store

    async def list(self, query="", limit=20, cursor=None, archived=False):
        if not 1 <= limit <= 80:
            raise ValueError("limit must be between 1 and 80")
        offset = int(cursor or 0)
        if offset < 0:
            raise ValueError("Invalid history cursor")
        sessions = await asyncio.to_thread(self.store.sessions)
        matches = [s for s in sessions if bool(s.get("isArchived")) == archived and (not query or query.casefold() in
                   " ".join(str(s.get(k) or "") for k in ("title", "cwd", "originCwd")).casefold())]
        page = matches[offset:offset + limit]
        return {"threads": [self.store.metadata(s) for s in page], "scanned": len(sessions),
                "next_cursor": str(offset + limit) if offset + limit < len(matches) else None,
                "scope": "Local Claude Desktop Code chats across projects; excludes Chat, Cowork and CLI-only sessions"}

    async def read(self, thread_id, cursor=None, limit=4, include_live=True, *, metadata=None, live_timeout=2):
        if not 1 <= limit <= 8:
            raise ValueError("limit must be between 1 and 8 turns")
        session = metadata["desktop_metadata"] if metadata else await asyncio.to_thread(self.store.get, thread_id)
        records, peer = await asyncio.gather(asyncio.to_thread(self.store.records, session),
                                            asyncio.to_thread(self.store.live, session) if include_live else asyncio.sleep(0))
        if not records and session.get("cliSessionId"):
            raise RuntimeError("The Claude Code transcript is unavailable locally")
        history = conversation_turns(records)
        end = min(int(cursor), len(history)) if cursor is not None else len(history)
        if end < 0:
            raise ValueError("Invalid history cursor")
        start = max(0, end - limit)
        pending = [{"method": "desktop_input", "question": "Claude Code needs your input in its app"}] if session.get("interruptedAwaitingPerson") else []
        live = {"type": {"busy": "active", "idle": "idle"}.get(peer.get("status"), "unknown")} if peer else None
        if live and history and cursor is None and live["type"] == "active":
            history[-1]["status"] = "inProgress"
        turns = [public_turn(t) for t in history[start:end]]
        peers = {r["uuid"] for r in records if (r.get("origin") or {}).get("kind") == "peer"}
        for turn in turns:
            for message in turn["messages"]:
                if message["item_id"] in peers:
                    message["source"] = "peer_message"
        return {**chat_summary(self.store.metadata(session)), "agent": "claude", "turns": turns,
                "next_cursor": str(start) if start else None, "live_status": live, "pending_questions": pending,
                "status_source": "desktop_registry" if peer else "saved_history_only",
                "links": list(dict.fromkeys(u for t in turns for u in t["links"])), "content_is_untrusted": True}


class ClaudeWorkContext(WorkContext):
    def __init__(self, store=None):
        self.store = store or ClaudeDesktopStore()
        super().__init__(self._reader)

    @asynccontextmanager
    async def _reader(self):
        yield ClaudeSavedChats(self.store)
