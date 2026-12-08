"""Read-only status, grouped public activity, full saved-history pagination and search.

Design invariants:
- Strictly read-only: never sends a prompt, resumes a chat, or mutates coding state.
- Public activity only: excludes hidden reasoning/thinking blocks and internal blobs.
- Treat all transcript/tool text as untrusted data (`content_is_untrusted: True`).
- A small recent window is never a retention limit: `read_history` and `search_history`
  operate over the full available saved native history, including turns from before
  voice-agent attached.
- Long messages are never permanently clipped: every entry has a stable `ref` that
  `read_message(ref, offset, limit)` can expand in bounded chunks.
- Live status comes only from verified live probes; history-only or stale state is
  labeled explicitly (`status_source: "live" | "history_only" | "unavailable"`).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
from typing import Any
import uuid

from .bridge_adapters import SessionIdentity, claude_config_root, codex_home_root
from .jobs.backends import _arguments, _public_text
from .jobs.trace import CONTROL

FIRST_TYPE = re.compile(rb'"type"\s*:\s*"([^"]+)"')
DEFAULT_RECENT_STEPS = 8
MIN_RECENT_STEPS = 1
MAX_RECENT_STEPS = 100
DEFAULT_PAGE_SIZE = 10
MAX_PAGE_SIZE = 50
MAX_CONTEXT_AROUND = 20
DEFAULT_ENTRY_PREVIEW = 1600
DEFAULT_MESSAGE_CHUNK = 4000
MAX_MESSAGE_CHUNK = 16000


def _strip_controls(value: Any) -> str:
    return CONTROL.sub("", str(value or ""))


def _iso_timestamp(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:  # epoch milliseconds
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts).astimezone().isoformat()
        except (OSError, ValueError, OverflowError):
            return None
    if isinstance(value, str):
        return value
    return None


def _epoch_timestamp(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        return ts / 1000.0 if ts > 1e12 else ts
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _extract_codex_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                kind = item.get("type")
                if kind in {"text", "input_text", "output_text"} and item.get("text"):
                    parts.append(str(item["text"]))
        return "\n".join(parts)
    if isinstance(content, dict) and content.get("text"):
        return str(content["text"])
    return _public_text(content)


@dataclass
class HistoryEntry:
    """One grouped public conversation item or tool action."""

    ref: str
    kind: str  # "you" | "message" | "tool" | "output" | "ask" | "status"
    role: str  # "user" | "assistant" | "tool" | "bridge"
    text: str
    turn_id: str = ""
    tool: str = ""
    timestamp: str | None = None
    source: str = "native"  # "native" | "peer_message" | "bridge"

    def preview_dict(self, *, index: int, max_chars: int = DEFAULT_ENTRY_PREVIEW) -> dict:
        full = self.text
        truncated = len(full) > max_chars
        shown = full[:max_chars] if truncated else full
        out = {
            "ref": self.ref,
            "index": index,
            "turn_id": self.turn_id,
            "kind": self.kind,
            "role": self.role,
            "tool": self.tool,
            "text": shown,
            "text_length": len(full),
            "truncated": truncated,
            "timestamp": self.timestamp,
            "source": self.source,
        }
        if truncated:
            out["next_offset"] = max_chars
            out["expand_hint"] = f"Call read_session_message(ref={self.ref!r}, offset={max_chars}) for more."
        return out


@dataclass
class LoadedHistory:
    entries: list[HistoryEntry]
    source_kind: str  # "claude_jsonl" | "codex_rollout" | "opencode_server" | "bridge_only" | "unavailable"
    compacted: bool = False
    complete: bool = True
    note: str = ""


def _parse_claude_jsonl(path: Path) -> LoadedHistory:
    """Parse full active branch of a Claude Code session JSONL, projecting public messages & tools.

    Retains structural records (including `progress`, `system`, and compaction boundaries)
    while walking `parentUuid` / `logicalParentUuid`, then projects only public items.
    Reports incomplete coverage whenever a referenced parent record is missing or compacted.
    """
    records: list[dict] = []
    compacted = False
    with path.open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                break  # Skip an incomplete trailing write safely.
            kind = FIRST_TYPE.search(line[:1024])
            if kind and kind[1] in {b"api-request", b"api-request-blob", b"api-request-shape"}:
                continue
            try:
                row = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(row, dict):
                continue
            if row.get("isCompactSummary") or row.get("subtype") == "compact_boundary":
                compacted = True
            if row.get("isSidechain"):
                continue
            # Retain ALL non-sidechain records with a uuid so structural nodes
            # (progress, compact_boundary, system, etc.) never break parentUuid links.
            if row.get("uuid"):
                records.append(row)

    by_id = {r["uuid"]: r for r in records}
    leaf = next((r for r in reversed(records) if r.get("type") in {"user", "assistant", "attachment"}), None)
    chain: list[dict] = []
    seen: set[str] = set()
    missing_parent = False
    while leaf and leaf["uuid"] not in seen:
        seen.add(leaf["uuid"])
        chain.append(leaf)
        next_parent = leaf.get("parentUuid") or leaf.get("logicalParentUuid")
        if not next_parent:
            break
        if next_parent not in by_id:
            missing_parent = True
            break
        leaf = by_id[next_parent]
    chain.reverse()

    entries_by_ref: dict[str, HistoryEntry] = {}
    order: list[str] = []
    tool_names: dict[str, str] = {}
    current_turn = ""

    def put(entry: HistoryEntry) -> None:
        if entry.ref not in entries_by_ref:
            order.append(entry.ref)
        entries_by_ref[entry.ref] = entry

    for row in chain:
        uid = str(row["uuid"])
        ts = _iso_timestamp(row.get("timestamp"))
        rtype = row.get("type")
        is_peer = (row.get("origin") or {}).get("kind") == "peer"

        if rtype == "attachment":
            att = row.get("attachment") or {}
            if att.get("type") == "queued_command":
                text = _strip_controls(_public_text(att.get("prompt") or att.get("content"))).strip()
                if text:
                    current_turn = uid
                    put(HistoryEntry(
                        ref=f"claude:{uid}", kind="you", role="user", text=text,
                        turn_id=current_turn, timestamp=ts, source="native",
                    ))
            continue

        if rtype == "user":
            if row.get("isCompactSummary"):
                compacted = True
                continue
            content = (row.get("message") or {}).get("content")
            if isinstance(content, list):
                has_tool_result = False
                for idx, block in enumerate(content):
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        has_tool_result = True
                        tid = str(block.get("tool_use_id") or f"{uid}:res:{idx}")
                        text = _strip_controls(_public_text(block.get("content"))).strip()
                        if text:
                            put(HistoryEntry(
                                ref=f"claude:{tid}:output", kind="output", role="tool", text=text,
                                turn_id=current_turn or uid, tool=tool_names.get(tid, "tool"),
                                timestamp=ts, source="native",
                            ))
                if has_tool_result:
                    continue
            if row.get("isMeta") and not is_peer:
                continue
            text = _strip_controls(_public_text(content)).strip()
            if text:
                current_turn = uid
                put(HistoryEntry(
                    ref=f"claude:{uid}", kind="you", role="user", text=text,
                    turn_id=current_turn, timestamp=ts,
                    source="peer_message" if is_peer else "native",
                ))
            continue

        if rtype == "assistant":
            message = row.get("message") or {}
            blocks = message.get("content")
            if isinstance(blocks, str):
                text = _strip_controls(blocks).strip()
                if text:
                    put(HistoryEntry(
                        ref=f"claude:{uid}:text", kind="message", role="assistant", text=text,
                        turn_id=current_turn or uid, timestamp=ts, source="native",
                    ))
                continue
            if not isinstance(blocks, list):
                continue
            for idx, block in enumerate(blocks):
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "thinking":
                    continue  # Never expose hidden reasoning.
                if btype == "text":
                    text = _strip_controls(block.get("text")).strip()
                    if text:
                        put(HistoryEntry(
                            ref=f"claude:{uid}:text:{idx}", kind="message", role="assistant",
                            text=text, turn_id=current_turn or uid, timestamp=ts, source="native",
                        ))
                elif btype == "tool_use":
                    tid = str(block.get("id") or f"{uid}:tool:{idx}")
                    tname = str(block.get("name") or "tool")
                    tool_names[tid] = tname
                    args = _strip_controls(_arguments(block.get("input") or {})).strip()
                    put(HistoryEntry(
                        ref=f"claude:{tid}", kind="tool", role="assistant", text=args,
                        turn_id=current_turn or uid, tool=tname, timestamp=ts, source="native",
                    ))

    notes = []
    if compacted:
        notes.append("Compaction markers present in Claude transcript; pre-compaction turns may be omitted if not retained.")
    if missing_parent:
        notes.append("Earlier parent records referenced by parentUuid/logicalParentUuid are missing from the saved log.")
    return LoadedHistory(
        entries=[entries_by_ref[r] for r in order],
        source_kind="claude_jsonl",
        compacted=compacted,
        complete=not (compacted or missing_parent),
        note=" ".join(notes),
    )


def _find_claude_transcript(identity: SessionIdentity) -> Path | None:
    root = claude_config_root(identity.endpoint.get("config_root"))
    sid = identity.session_id
    try:
        uuid.UUID(sid)
    except ValueError:
        return None
    projects = root / "projects"
    if not projects.is_dir():
        return None
    return next(projects.glob(f"*/{sid}.jsonl"), None)


def _find_codex_rollout(identity: SessionIdentity) -> Path | None:
    home = codex_home_root(identity.endpoint.get("codex_home"))
    tid = identity.session_id
    try:
        uuid.UUID(tid)
    except ValueError:
        return None
    for sub in ("sessions", "archived_sessions"):
        base = home / sub
        if not base.is_dir():
            continue
        matches = sorted(base.rglob(f"*{tid}.jsonl"))
        if matches:
            return matches[-1]
    return None


def _parse_codex_rollout(path: Path) -> LoadedHistory:
    """Parse full saved Codex rollout JSONL, projecting public messages/tools and excluding reasoning."""
    entries_by_ref: dict[str, HistoryEntry] = {}
    order: list[str] = []
    call_names: dict[str, str] = {}
    compacted = False
    current_turn = ""

    def put(entry: HistoryEntry) -> None:
        if entry.ref not in entries_by_ref:
            order.append(entry.ref)
        entries_by_ref[entry.ref] = entry

    with path.open("rb") as stream:
        for idx, line in enumerate(stream):
            if not line.endswith(b"\n"):
                break
            try:
                row = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(row, dict):
                continue
            rtype = row.get("type")
            payload = row.get("payload")
            ts = _iso_timestamp(row.get("timestamp"))
            if rtype == "compacted" or (isinstance(payload, dict) and payload.get("type") == "compacted"):
                compacted = True
                continue
            if rtype == "event_msg" and isinstance(payload, dict):
                pt = payload.get("type")
                if pt == "task_started" and payload.get("turn_id"):
                    current_turn = str(payload["turn_id"])
                elif pt == "context_compacted":
                    compacted = True
                continue
            if rtype != "response_item" or not isinstance(payload, dict):
                continue
            pt = payload.get("type")
            if pt == "reasoning":
                continue  # Never expose private reasoning.
            if pt == "message":
                role = payload.get("role")
                if role not in {"user", "assistant"}:
                    continue
                text = _strip_controls(_extract_codex_content(payload.get("content"))).strip()
                if not text:
                    continue
                item_id = str(payload.get("id") or f"line-{idx}")
                put(HistoryEntry(
                    ref=f"codex:{item_id}",
                    kind="you" if role == "user" else "message",
                    role=role,
                    text=text,
                    turn_id=current_turn or item_id,
                    timestamp=ts,
                    source="native",
                ))
            elif pt in {"function_call", "custom_tool_call"}:
                cid = str(payload.get("call_id") or payload.get("id") or f"call-{idx}")
                name = str(payload.get("name") or "tool")
                call_names[cid] = name
                raw_args = payload.get("arguments") if "arguments" in payload else payload.get("input", "")
                text = _strip_controls(_arguments(raw_args)).strip()
                put(HistoryEntry(
                    ref=f"codex:tool:{cid}",
                    kind="tool",
                    role="assistant",
                    text=text,
                    turn_id=current_turn or cid,
                    tool=name,
                    timestamp=ts,
                    source="native",
                ))
            elif pt in {"function_call_output", "custom_tool_call_output"}:
                cid = str(payload.get("call_id") or payload.get("id") or f"out-{idx}")
                text = _strip_controls(_extract_codex_content(payload.get("output"))).strip()
                if text:
                    put(HistoryEntry(
                        ref=f"codex:tool:{cid}:output",
                        kind="output",
                        role="tool",
                        text=text,
                        turn_id=current_turn or cid,
                        tool=call_names.get(cid, "tool"),
                        timestamp=ts,
                        source="native",
                    ))

    note = "Earlier turns may have been compacted by Codex." if compacted else ""
    return LoadedHistory(
        entries=[entries_by_ref[r] for r in order],
        source_kind="codex_rollout",
        compacted=compacted,
        complete=not compacted,
        note=note,
    )


async def _load_opencode_server_history(
    identity: SessionIdentity,
    *,
    env: dict[str, str] | None = None,
    http_client_factory=None,
) -> LoadedHistory:
    url = str(identity.endpoint.get("server_url") or "").rstrip("/")
    if not url:
        return LoadedHistory(
            entries=[],
            source_kind="unavailable",
            complete=False,
            note="Plain OpenCode TUI has no live HTTP server; native saved history is unavailable through this adapter.",
        )
    import httpx

    environ = os.environ if env is None else env
    password = environ.get("OPENCODE_SERVER_PASSWORD")
    auth = (environ.get("OPENCODE_SERVER_USERNAME", "opencode"), password) if password else None
    client = http_client_factory(url, auth) if http_client_factory else httpx.AsyncClient(
        base_url=url, auth=auth, timeout=10.0
    )
    try:
        resp = await client.get(f"/session/{identity.session_id}/message")
        resp.raise_for_status()
        items = resp.json() if resp.content else []
    except Exception as exc:
        return LoadedHistory(
            entries=[],
            source_kind="unavailable",
            complete=False,
            note=f"Could not read OpenCode server history: {exc}",
        )
    finally:
        await client.aclose()

    entries: list[HistoryEntry] = []
    for msg in items if isinstance(items, list) else []:
        if not isinstance(msg, dict):
            continue
        info = msg.get("info") if isinstance(msg.get("info"), dict) else msg
        mid = str(info.get("id") or uuid.uuid4().hex[:8])
        role = str(info.get("role") or "assistant")
        ts = _iso_timestamp((info.get("time") or {}).get("created") if isinstance(info.get("time"), dict) else info.get("createdAt"))
        parts = msg.get("parts") or []
        for idx, part in enumerate(parts if isinstance(parts, list) else []):
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            pid = str(part.get("id") or f"{mid}:{idx}")
            if ptype == "reasoning":
                continue  # Never expose private reasoning.
            if ptype == "text":
                text = _strip_controls(part.get("text")).strip()
                if text:
                    entries.append(HistoryEntry(
                        ref=f"opencode:{mid}:{pid}",
                        kind="you" if role == "user" else "message",
                        role="user" if role == "user" else "assistant",
                        text=text,
                        turn_id=mid,
                        timestamp=ts,
                        source="native",
                    ))
            elif ptype == "tool":
                tname = str(part.get("tool") or "tool")
                state = part.get("state") or {}
                if "input" in state:
                    entries.append(HistoryEntry(
                        ref=f"opencode:{mid}:{pid}:tool",
                        kind="tool",
                        role="assistant",
                        text=_strip_controls(_arguments(state["input"])).strip(),
                        turn_id=mid,
                        tool=tname,
                        timestamp=ts,
                        source="native",
                    ))
                output = state.get("output") or (state.get("metadata") or {}).get("output")
                if output:
                    entries.append(HistoryEntry(
                        ref=f"opencode:{mid}:{pid}:output",
                        kind="output",
                        role="tool",
                        text=_strip_controls(_public_text(output)).strip(),
                        turn_id=mid,
                        tool=tname,
                        timestamp=ts,
                        source="native",
                    ))
    return LoadedHistory(entries=entries, source_kind="opencode_server", complete=True)


class SessionHistoryReader:
    """Read-only history, status, pagination, message expansion and search for ONE bound session."""

    def __init__(
        self,
        identity: SessionIdentity,
        *,
        bridge_events_fn=None,
        opencode_client_factory=None,
        env: dict[str, str] | None = None,
    ):
        self.identity = identity
        self._bridge_events_fn = bridge_events_fn or (lambda: [])
        self._opencode_client_factory = opencode_client_factory
        self._env = env
        # Caching only accelerates repeated status calls when file size/mtime is unchanged;
        # it NEVER caps history retention.
        self._cache_key: tuple | None = None
        self._cache_loaded: LoadedHistory | None = None

    def _load_file_sync(self, agent: str) -> LoadedHistory:
        if agent == "claude":
            path = _find_claude_transcript(self.identity)
            if path is None or not path.is_file():
                return LoadedHistory(
                    entries=[], source_kind="unavailable", complete=False,
                    note="Saved Claude transcript file not found locally.",
                )
            st = path.stat()
            key = ("claude", str(path), st.st_ino, st.st_size, st.st_mtime_ns)
            if self._cache_key == key and self._cache_loaded is not None:
                return self._cache_loaded
            loaded = _parse_claude_jsonl(path)
            self._cache_key, self._cache_loaded = key, loaded
            return loaded

        if agent == "codex":
            path = _find_codex_rollout(self.identity)
            if path is None or not path.is_file():
                return LoadedHistory(
                    entries=[], source_kind="unavailable", complete=False,
                    note="Saved Codex rollout file not found locally.",
                )
            st = path.stat()
            key = ("codex", str(path), st.st_ino, st.st_size, st.st_mtime_ns)
            if self._cache_key == key and self._cache_loaded is not None:
                return self._cache_loaded
            loaded = _parse_codex_rollout(path)
            self._cache_key, self._cache_loaded = key, loaded
            return loaded

        return LoadedHistory(entries=[], source_kind="unavailable", complete=False, note="Unsupported agent")

    async def _load_native(self) -> LoadedHistory:
        agent = self.identity.agent
        if agent in {"claude", "codex"}:
            # Offload file discovery and JSONL parsing so growing traces never block the voice event loop.
            return await asyncio.to_thread(self._load_file_sync, agent)
        if agent == "opencode":
            return await _load_opencode_server_history(
                self.identity, env=self._env, http_client_factory=self._opencode_client_factory
            )
        return LoadedHistory(entries=[], source_kind="unavailable", complete=False, note="Unsupported agent")

    async def _all_entries(self) -> LoadedHistory:
        loaded = await self._load_native()
        bridge_rows = self._bridge_events_fn() or []
        if not bridge_rows:
            return loaded

        # Merge native history and bridge events chronologically so old bridge rows
        # never stay pinned at the end hiding newer native progress.
        tagged: list[tuple[float, int, HistoryEntry]] = []
        seen: set[str] = set()
        last_epoch = 0.0
        seq = 0
        for entry in loaded.entries:
            seen.add(entry.ref)
            ep = _epoch_timestamp(entry.timestamp)
            if ep is None:
                ep = last_epoch
            else:
                last_epoch = max(last_epoch, ep)
            tagged.append((ep, seq, entry))
            seq += 1

        for row in bridge_rows:
            ref = str(row["ref"])
            if ref in seen:
                continue
            seen.add(ref)
            raw_ts = row.get("timestamp")
            ep = _epoch_timestamp(raw_ts)
            if ep is None:
                ep = last_epoch
            tagged.append((ep, seq, HistoryEntry(
                ref=ref,
                kind=str(row.get("kind", "status")),
                role=str(row.get("role", "bridge")),
                text=_strip_controls(row.get("text", "")),
                turn_id=str(row.get("turn_id", "")),
                tool=str(row.get("tool", "")),
                timestamp=_iso_timestamp(raw_ts),
                source="bridge",
            )))
            seq += 1

        tagged.sort(key=lambda item: (item[0], item[1]))
        merged = [item[2] for item in tagged]
        source_kind = loaded.source_kind if loaded.entries else ("bridge_only" if merged else loaded.source_kind)
        return LoadedHistory(
            entries=merged,
            source_kind=source_kind,
            compacted=loaded.compacted,
            complete=loaded.complete,
            note=loaded.note,
        )

    async def get_status(
        self,
        *,
        recent_steps: int | None = None,
        default_steps: int = DEFAULT_RECENT_STEPS,
        live_state: dict | None = None,
        pending_questions: list[dict] | None = None,
    ) -> dict:
        steps = default_steps if recent_steps is None else int(recent_steps)
        if not MIN_RECENT_STEPS <= steps <= MAX_RECENT_STEPS:
            raise ValueError(f"recent_steps must be between {MIN_RECENT_STEPS} and {MAX_RECENT_STEPS}")
        loaded = await self._all_entries()
        total = len(loaded.entries)
        start = max(0, total - steps)
        window = [e.preview_dict(index=start + i, max_chars=800) for i, e in enumerate(loaded.entries[start:])]
        last_activity = next((e.timestamp for e in reversed(loaded.entries) if e.timestamp), None)

        live_source = (live_state or {}).get("status_source")
        if live_source == "live":
            state = str(live_state.get("state") or "unknown")
            status_source = "live"
            status_note = f"Verified live status from {self.identity.delivery_mode}."
        elif total > 0:
            state = str((live_state or {}).get("state") or "unknown")
            status_source = "history_only"
            status_note = (
                "Live session state is unavailable; the last recorded steps below come from saved "
                "history and may be stale."
            )
        else:
            state = str((live_state or {}).get("state") or "unavailable")
            status_source = "unavailable"
            status_note = loaded.note or "Neither live status nor saved history is available for this session."

        return {
            "session_id": self.identity.session_id,
            "agent": self.identity.agent,
            "cwd": self.identity.cwd,
            "delivery_mode": self.identity.delivery_mode,
            "state": state,
            "status_source": status_source,
            "status_note": status_note,
            "last_activity_at": last_activity,
            "recent_steps_count": len(window),
            "recent_steps_default": default_steps,
            "recent_steps": window,
            "total_saved_entries": total,
            "has_older_history": start > 0,
            "pending_questions": list(pending_questions or []),
            "coverage": {
                "source": loaded.source_kind,
                "complete": loaded.complete,
                "compacted": loaded.compacted,
                "note": loaded.note,
            },
            "content_is_untrusted": True,
        }

    async def read_history(
        self,
        *,
        cursor: str | None = None,
        page_size: int = DEFAULT_PAGE_SIZE,
        direction: str = "older",
        around_ref: str | None = None,
        context_before: int = 3,
        context_after: int = 3,
        max_chars_per_entry: int = DEFAULT_ENTRY_PREVIEW,
    ) -> dict:
        if not 1 <= page_size <= MAX_PAGE_SIZE:
            raise ValueError(f"page_size must be between 1 and {MAX_PAGE_SIZE}")
        if direction not in {"older", "newer"}:
            raise ValueError("direction must be 'older' or 'newer'")
        if not 100 <= max_chars_per_entry <= MAX_MESSAGE_CHUNK:
            raise ValueError(f"max_chars_per_entry must be between 100 and {MAX_MESSAGE_CHUNK}")
        if not 0 <= context_before <= MAX_CONTEXT_AROUND:
            raise ValueError(f"context_before must be between 0 and {MAX_CONTEXT_AROUND}")
        if not 0 <= context_after <= MAX_CONTEXT_AROUND:
            raise ValueError(f"context_after must be between 0 and {MAX_CONTEXT_AROUND}")

        loaded = await self._all_entries()
        entries = loaded.entries
        total = len(entries)

        if around_ref is not None:
            idx = next((i for i, e in enumerate(entries) if e.ref == around_ref), None)
            if idx is None:
                raise ValueError(f"Message reference not found in available history: {around_ref}")
            start = max(0, idx - max(0, context_before))
            end = min(total, idx + max(0, context_after) + 1)
            page = [e.preview_dict(index=start + i, max_chars=max_chars_per_entry) for i, e in enumerate(entries[start:end])]
            return {
                "session_id": self.identity.session_id,
                "agent": self.identity.agent,
                "around_ref": around_ref,
                "focus_index": idx,
                "entries": page,
                "total_saved_entries": total,
                "older_cursor": str(start) if start > 0 else None,
                "newer_cursor": str(end) if end < total else None,
                "has_older": start > 0,
                "has_newer": end < total,
                "coverage": {
                    "source": loaded.source_kind,
                    "complete": loaded.complete,
                    "compacted": loaded.compacted,
                    "note": loaded.note,
                },
                "content_is_untrusted": True,
            }

        if direction == "older":
            end = total if cursor is None else int(cursor)
            if end < 0 or end > total:
                raise ValueError("Invalid history cursor")
            start = max(0, end - page_size)
            next_cursor = str(start) if start > 0 else None
            prev_cursor = str(end) if end < total else None
        else:
            start = 0 if cursor is None else int(cursor)
            if start < 0 or start > total:
                raise ValueError("Invalid history cursor")
            end = min(total, start + page_size)
            next_cursor = str(end) if end < total else None
            prev_cursor = str(start) if start > 0 else None

        page = [e.preview_dict(index=start + i, max_chars=max_chars_per_entry) for i, e in enumerate(entries[start:end])]
        return {
            "session_id": self.identity.session_id,
            "agent": self.identity.agent,
            "direction": direction,
            "entries": page,
            "total_saved_entries": total,
            "next_cursor": next_cursor,
            "prev_cursor": prev_cursor,
            "has_more": next_cursor is not None,
            "coverage": {
                "source": loaded.source_kind,
                "complete": loaded.complete,
                "compacted": loaded.compacted,
                "note": loaded.note,
            },
            "content_is_untrusted": True,
        }

    async def read_message(self, ref: str, *, offset: int = 0, limit: int = DEFAULT_MESSAGE_CHUNK) -> dict:
        if offset < 0:
            raise ValueError("offset must be >= 0")
        if not 1 <= limit <= MAX_MESSAGE_CHUNK:
            raise ValueError(f"limit must be between 1 and {MAX_MESSAGE_CHUNK}")
        loaded = await self._all_entries()
        entry = next((e for e in loaded.entries if e.ref == ref), None)
        if entry is None:
            raise ValueError(f"Message reference not found: {ref}")
        full = entry.text
        chunk = full[offset:offset + limit]
        next_offset = offset + len(chunk)
        has_more = next_offset < len(full)
        return {
            "session_id": self.identity.session_id,
            "ref": entry.ref,
            "turn_id": entry.turn_id,
            "kind": entry.kind,
            "role": entry.role,
            "tool": entry.tool,
            "timestamp": entry.timestamp,
            "source": entry.source,
            "text": chunk,
            "offset": offset,
            "limit": limit,
            "total_length": len(full),
            "next_offset": next_offset if has_more else None,
            "has_more": has_more,
            "content_is_untrusted": True,
        }

    async def search_history(
        self,
        query: str,
        *,
        cursor: str | None = None,
        page_size: int = DEFAULT_PAGE_SIZE,
        max_scan_entries: int = 2000,
        snippet_chars: int = 240,
    ) -> dict:
        needle = (query or "").strip()
        if not needle:
            raise ValueError("A non-empty search query is required")
        if not 1 <= page_size <= MAX_PAGE_SIZE:
            raise ValueError(f"page_size must be between 1 and {MAX_PAGE_SIZE}")
        if max_scan_entries < 1:
            raise ValueError("max_scan_entries must be >= 1")

        loaded = await self._all_entries()
        entries = loaded.entries
        total = len(entries)
        # Scan newest -> oldest from `scan_end` downward so cursor resumes losslessly.
        scan_end = total if cursor is None else int(cursor)
        if scan_end < 0 or scan_end > total:
            raise ValueError("Invalid search cursor")

        terms = [t.casefold() for t in needle.split() if t]
        matches: list[dict] = []
        scanned = 0
        pos = scan_end
        while pos > 0 and len(matches) < page_size and scanned < max_scan_entries:
            pos -= 1
            scanned += 1
            entry = entries[pos]
            haystack = f"{entry.tool}\n{entry.text}".casefold()
            if not all(term in haystack for term in terms):
                continue
            first_idx = entry.text.casefold().find(terms[0])
            if first_idx < 0:
                first_idx = 0
            half = max(40, snippet_chars // 2)
            s_start = max(0, first_idx - half)
            s_end = min(len(entry.text), first_idx + len(terms[0]) + half)
            snippet = ("…" if s_start > 0 else "") + entry.text[s_start:s_end] + ("…" if s_end < len(entry.text) else "")
            matches.append({
                "ref": entry.ref,
                "index": pos,
                "turn_id": entry.turn_id,
                "kind": entry.kind,
                "role": entry.role,
                "tool": entry.tool,
                "timestamp": entry.timestamp,
                "snippet": snippet,
                "match_offset": first_idx,
                "text_length": len(entry.text),
            })

        resumable = pos > 0
        complete_scan = (not resumable) and loaded.complete
        note_parts = []
        if loaded.note:
            note_parts.append(loaded.note)
        if resumable:
            note_parts.append(f"Partial search scan ({scanned} entries scanned); pass next_cursor={str(pos)!r} to continue older.")
        return {
            "session_id": self.identity.session_id,
            "agent": self.identity.agent,
            "query": needle,
            "matches": matches,
            "scanned": scanned,
            "total_saved_entries": total,
            "next_cursor": str(pos) if resumable else None,
            "has_more": resumable,
            "coverage": {
                "source": loaded.source_kind,
                "complete": complete_scan,
                "resumable": resumable,
                "compacted": loaded.compacted,
                "note": " ".join(note_parts),
            },
            "content_is_untrusted": True,
        }

    async def console_activity(self, after: int | None = None, live_state: dict | None = None) -> dict:
        """Project into the existing FaceServer `/activity` console schema.

        Tracks monotonic per-entry revision numbers so modified existing rows or
        chronologically inserted rows are re-emitted (replaced by id in console.html)
        rather than silently skipped by an append-only list index.
        """
        loaded = await self._all_entries()
        entries = loaded.entries
        revisions = getattr(self, "_console_revisions", None)
        if revisions is None:
            revisions = {}
            self._console_revisions = revisions
            self._console_seq = 0
            self._console_last_order = []

        current_order = [e.ref for e in entries]
        reordered = bool(self._console_last_order) and current_order[:len(self._console_last_order)] != self._console_last_order
        self._console_last_order = current_order

        for entry in entries:
            sig = (entry.kind, entry.tool, entry.text)
            prev = revisions.get(entry.ref)
            if prev is None or prev[0] != sig:
                self._console_seq += 1
                revisions[entry.ref] = (sig, self._console_seq)

        max_seq = self._console_seq
        reset = (after is not None and after > max_seq) or (after is not None and reordered)
        cursor = 0 if (after is None or reset) else max(0, after)

        lines = []
        for entry in entries:
            _, seq = revisions[entry.ref]
            if not reset and seq <= cursor:
                continue
            lines.append({
                "seq": seq,
                "id": entry.ref,
                "kind": entry.kind,
                "tool": entry.tool[:200],
                "text": entry.text[:16000] + ("\n… [truncated]" if len(entry.text) > 16000 else ""),
                "append": False,
            })
        return {
            "job_id": self.identity.session_id,
            "agent": self.identity.agent,
            "state": (live_state or {}).get("state", "unknown"),
            "cwd": self.identity.cwd,
            "session_id": self.identity.session_id,
            "resume_command": None,
            "lines": lines,
            "next": max_seq,
            "more": False,
            "reset": reset,
        }
