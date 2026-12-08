"""Local authenticated session bridge, singleton mic lock, and coding-session CLI helpers.

One local voice-agent daemon holds the singleton lock (one mic/speaker owner) and
serves an authenticated HTTP-over-Unix-socket bridge. Coding sessions invoke fast
stdlib helper subcommands (`voice-agent bridge ...`) through their existing shell tool.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import deque
import contextlib
from dataclasses import dataclass, field
import fcntl
import hashlib
import hmac
import http.client
import json
import logging
import os
from pathlib import Path
import secrets
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Awaitable, Callable
import uuid

from .bridge_adapters import (
    BaseDeliveryAdapter,
    SessionIdentity,
    ancestor_pids,
    identify_session,
    make_delivery_adapter,
    pid_matches,
    proc_start,
)
from .bridge_history import (
    DEFAULT_RECENT_STEPS,
    MAX_RECENT_STEPS,
    MIN_RECENT_STEPS,
    SessionHistoryReader,
)

log = logging.getLogger("voice_agent.bridge")

DEFAULT_BRIDGE_DIR = Path("~/.local/share/voice-agent/bridge").expanduser()
DEFAULT_AUDIO_LOCK = Path("~/.local/share/voice-agent/audio.lock").expanduser()
BRIDGE_PROTOCOL_VERSION = 1
MAX_QUESTION_TIMEOUT = 1800
DEFAULT_QUESTION_TIMEOUT = 300


def audio_lock_path(override: str | Path | None = None) -> Path:
    if override is not None:
        return Path(override).expanduser().resolve()
    env_path = os.environ.get("VOICE_AGENT_AUDIO_LOCK")
    if env_path:
        return Path(env_path).expanduser().resolve()
    return DEFAULT_AUDIO_LOCK.resolve()


class AudioOwnerLock:
    """Global per-user flock enforcing ONE microphone/speaker owner across standalone & bridge modes."""

    def __init__(self, path: str | Path | None = None):
        self.path = audio_lock_path(path)
        self._fd: int | None = None

    def acquire(self) -> None:
        _ensure_private_dir(self.path.parent)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise SingletonLockError(
                "Another voice-agent process already owns the local microphone/speaker."
            ) from None
        self._fd = fd
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        os.fsync(fd)

    def release(self) -> None:
        if self._fd is not None:
            fd, self._fd = self._fd, None
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)


def bridge_dir(override: str | Path | None = None) -> Path:
    if override is not None:
        return Path(override).expanduser().resolve()
    env_dir = os.environ.get("VOICE_AGENT_BRIDGE_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return DEFAULT_BRIDGE_DIR.resolve()


def _ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)
    return path


def _atomic_write_json(path: Path, data: dict, mode: int = 0o600) -> None:
    _ensure_private_dir(path.parent)
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex[:8]}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, mode)
        tmp.replace(path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def _atomic_write_text(path: Path, content: str, mode: int = 0o600) -> None:
    _ensure_private_dir(path.parent)
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex[:8]}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, mode)
        tmp.replace(path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def _choose_socket_path(root: Path) -> Path:
    """Choose a private AF_UNIX path well under the 104-byte POSIX limit."""
    direct = root / "bridge.sock"
    if len(str(direct).encode("utf-8")) <= 92:
        return direct
    digest = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:12]
    short_dir = Path(tempfile.gettempdir()) / f"va-br-{os.getuid()}-{digest}"
    _ensure_private_dir(short_dir)
    return short_dir / "b.sock"


class BridgeSettings:
    """Persisted user settings for attached-session bridge behavior."""

    def __init__(self, root: Path):
        self.root = root
        self.path = root / "settings.json"

    def load(self) -> dict:
        if not self.path.exists():
            return {"recent_steps_default": DEFAULT_RECENT_STEPS}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            steps = int(data.get("recent_steps_default", DEFAULT_RECENT_STEPS))
            if not MIN_RECENT_STEPS <= steps <= MAX_RECENT_STEPS:
                steps = DEFAULT_RECENT_STEPS
            return {"recent_steps_default": steps}
        except (OSError, ValueError, TypeError):
            return {"recent_steps_default": DEFAULT_RECENT_STEPS}

    @property
    def recent_steps_default(self) -> int:
        return int(self.load()["recent_steps_default"])

    def set_recent_steps_default(self, steps: int) -> dict:
        value = int(steps)
        if not MIN_RECENT_STEPS <= value <= MAX_RECENT_STEPS:
            raise ValueError(f"recent_steps_default must be between {MIN_RECENT_STEPS} and {MAX_RECENT_STEPS}")
        data = {"recent_steps_default": value}
        _atomic_write_json(self.path, data, mode=0o600)
        return data


class SingletonLockError(RuntimeError):
    """Raised when another local voice-agent daemon already owns the microphone."""


class SingletonLock:
    """Non-blocking flock guard enforcing one mic/speaker owner per local bridge root."""

    def __init__(self, root: Path):
        self.root = _ensure_private_dir(root)
        self.path = self.root / "daemon.lock"
        self._fd: int | None = None

    def acquire(self) -> None:
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise SingletonLockError("Another voice-agent daemon is already running for this user.") from None
        self._fd = fd
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        os.fsync(fd)

    def release(self) -> None:
        if self._fd is not None:
            fd, self._fd = self._fd, None
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)


@dataclass
class PendingQuestion:
    question_id: str
    bridge_id: str
    question: str
    options: list[str]
    created_at: float
    deadline: float
    future: asyncio.Future
    state: str = "pending"  # pending | announced | answered | cancelled | expired | disconnected
    answer: str | None = None
    idempotency_key: str | None = None

    def is_open(self) -> bool:
        return self.state in {"pending", "announced"} and not self.future.done() and time.monotonic() < self.deadline


@dataclass
class AttachedSession:
    bridge_id: str
    token: str
    identity: SessionIdentity
    adapter: BaseDeliveryAdapter
    history: SessionHistoryReader
    attached_at: float = field(default_factory=time.time)
    mailbox: deque[dict] = field(default_factory=deque)
    mailbox_waiters: list[asyncio.Event] = field(default_factory=list)
    bridge_events: list[dict] = field(default_factory=list)
    sent_messages: dict[str, tuple[str, dict]] = field(default_factory=dict)
    inflight_messages: dict[str, tuple[str, asyncio.Future]] = field(default_factory=dict)
    last_native_check: float = 0.0

    def enqueue_mailbox(self, item: dict) -> None:
        self.mailbox.append(item)
        for ev in list(self.mailbox_waiters):
            ev.set()

    def record_event(self, *, kind: str, role: str, text: str, tool: str = "", ref: str | None = None) -> dict:
        event = {
            "ref": ref or f"bridge:{self.bridge_id}:{uuid.uuid4().hex[:10]}",
            "kind": kind,
            "role": role,
            "tool": tool,
            "text": text,
            "timestamp": time.time(),
        }
        self.bridge_events.append(event)
        return event


class SessionBridge:
    """In-process controller + private UDS HTTP server bridging attached coding sessions to voice."""

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        on_notify_voice: Callable[..., Awaitable[None]] | None = None,
        on_face: Callable[..., Awaitable[None]] | None = None,
        adapter_factory=None,
        history_factory=None,
        face_url: str = "",
        liveness_interval: float = 2.0,
        native_liveness_interval: float = 10.0,
    ):
        self.root = _ensure_private_dir(bridge_dir(root))
        self.settings = BridgeSettings(self.root)
        self.lock = SingletonLock(self.root)
        self.socket_path = _choose_socket_path(self.root)
        self.token_path = self.root / "daemon.token"
        self.meta_path = self.root / "daemon.json"
        self.daemon_token = secrets.token_hex(32)
        self.face_url = face_url
        self._on_notify_voice = on_notify_voice
        self._on_face = on_face
        self._adapter_factory = adapter_factory
        self._history_factory = history_factory
        self._liveness_interval = max(0.05, float(liveness_interval))
        self._native_liveness_interval = max(0.05, float(native_liveness_interval))

        self.sessions: dict[str, AttachedSession] = {}
        self.active_bridge_id: str | None = None
        self.questions: dict[str, PendingQuestion] = {}
        self._idempotency: dict[tuple[str, str], str] = {}
        self._runner = None
        self._socket_inode: int | None = None
        self._liveness_task: asyncio.Task | None = None
        self._started = False
        self._closing = False
        self.voice_connected = False
        self.audio_active = False

    def _auth_ok(self, request, expected: str) -> bool:
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        provided = header[7:].strip()
        return bool(provided) and hmac.compare_digest(provided, expected)

    def _session_for_request(self, request, bridge_id: str) -> AttachedSession | None:
        session = self.sessions.get(bridge_id)
        if session is None:
            return None
        if self._auth_ok(request, session.token) or self._auth_ok(request, self.daemon_token):
            return session
        return None

    async def start(self) -> dict:
        from aiohttp import web

        if self._started:
            return self.daemon_metadata()
        self.lock.acquire()
        try:
            if self.socket_path.exists():
                self.socket_path.unlink(missing_ok=True)
            _atomic_write_text(self.token_path, self.daemon_token + "\n", mode=0o600)

            app = web.Application()
            app.router.add_get("/health", self._http_health)
            app.router.add_post("/sessions/register", self._http_register)
            app.router.add_post("/sessions/{bridge_id}/detach", self._http_detach)
            app.router.add_post("/sessions/{bridge_id}/update", self._http_update)
            app.router.add_post("/sessions/{bridge_id}/ask", self._http_ask)
            app.router.add_post("/sessions/{bridge_id}/questions/{question_id}/cancel", self._http_cancel_question)
            app.router.add_get("/sessions/{bridge_id}/inbox/poll", self._http_poll_inbox)
            app.router.add_get("/sessions/{bridge_id}/status", self._http_session_status)

            self._runner = web.AppRunner(app)
            await self._runner.setup()
            site = web.UnixSite(self._runner, str(self.socket_path))
            await site.start()
            os.chmod(self.socket_path, 0o600)
            self._socket_inode = self.socket_path.lstat().st_ino

            meta = self.daemon_metadata()
            _atomic_write_json(self.meta_path, meta, mode=0o600)
            self._started = True
            self._closing = False
            self._liveness_task = asyncio.create_task(self._watch_liveness(), name="bridge-liveness")
            return meta
        except Exception:
            await self.close()
            raise

    def daemon_metadata(self) -> dict:
        return {
            "protocol_version": BRIDGE_PROTOCOL_VERSION,
            "pid": os.getpid(),
            "proc_start": proc_start(os.getpid()),
            "socket_path": str(self.socket_path),
            "token_path": str(self.token_path),
            "face_url": self.face_url,
            "started_at": time.time(),
        }

    async def close(self) -> None:
        self._closing = True
        if self._liveness_task is not None:
            self._liveness_task.cancel()
            await asyncio.gather(self._liveness_task, return_exceptions=True)
            self._liveness_task = None

        # Unblock every waiting coding-session ask helper immediately on voice quit.
        for q in list(self.questions.values()):
            if not q.future.done():
                q.state = "disconnected"
                q.future.set_result({
                    "question_id": q.question_id,
                    "status": "voice_disconnected",
                    "note": "Voice agent stopped or detached; ask the user in the terminal.",
                })
        self.questions.clear()

        # Detach all sessions cleanly without stopping or interrupting original coding work.
        for sess in list(self.sessions.values()):
            for ev in list(sess.mailbox_waiters):
                ev.set()
            with contextlib.suppress(Exception):
                await sess.adapter.close()
        self.sessions.clear()
        self.active_bridge_id = None

        if self._runner is not None:
            with contextlib.suppress(Exception):
                await self._runner.cleanup()
            self._runner = None

        if self._socket_inode is not None:
            with contextlib.suppress(FileNotFoundError):
                if self.socket_path.lstat().st_ino == self._socket_inode:
                    self.socket_path.unlink()
            self._socket_inode = None
        with contextlib.suppress(OSError):
            self.meta_path.unlink(missing_ok=True)
        self._started = False
        self.lock.release()

    async def _watch_liveness(self) -> None:
        while not self._closing:
            await asyncio.sleep(self._liveness_interval)
            now = time.monotonic()
            for bridge_id, sess in list(self.sessions.items()):
                pid = sess.identity.pid
                if pid is not None:
                    if not pid_matches(pid, sess.identity.proc_start):
                        log.info("Attached session %s (pid=%s) exited; detaching and expiring questions.", bridge_id, pid)
                        await self.detach_session(bridge_id, reason="session_exited")
                elif sess.identity.delivery_mode in {"native_codex_daemon", "native_opencode_server"}:
                    if now - sess.last_native_check < self._native_liveness_interval:
                        continue
                    sess.last_native_check = now
                    try:
                        # Bounded read-only probe; never starts or resumes a runtime.
                        live = await asyncio.wait_for(sess.adapter.check_live(), timeout=3.0)
                    except Exception:
                        continue
                    if live.get("alive") is False:
                        log.info("Native session %s disappeared; detaching and expiring questions.", bridge_id)
                        await self.detach_session(bridge_id, reason="session_exited")

    # ------------------------------------------------------------------
    # Session registration & lifecycle
    # ------------------------------------------------------------------

    async def register_session(self, identity: SessionIdentity) -> dict:
        # Idempotent registration for repeated bootstrap calls from the same exact session.
        for existing in self.sessions.values():
            if (
                existing.identity.agent == identity.agent
                and existing.identity.session_id == identity.session_id
                and existing.identity.pid == identity.pid
                and existing.identity.proc_start == identity.proc_start
            ):
                existing.identity = identity
                self.active_bridge_id = existing.bridge_id
                if self._on_face:
                    await self._on_face(type="identity", who=identity.agent)
                return {
                    "bridge_id": existing.bridge_id,
                    "session_token": existing.token,
                    "reused_binding": True,
                    "active": True,
                    "recent_steps_default": self.settings.recent_steps_default,
                    **identity.to_dict(),
                }

        bridge_id = "br-" + uuid.uuid4().hex[:10]
        token = secrets.token_hex(24)
        events_ref: list[dict] = []

        def enqueue_fn(item: dict) -> None:
            sess_obj = self.sessions.get(bridge_id)
            if sess_obj is not None:
                sess_obj.enqueue_mailbox(item)

        adapter = (
            self._adapter_factory(identity, enqueue_fn=enqueue_fn)
            if self._adapter_factory is not None
            else make_delivery_adapter(identity, enqueue_fn=enqueue_fn)
        )
        history = (
            self._history_factory(identity, bridge_events_fn=lambda: events_ref)
            if self._history_factory is not None
            else SessionHistoryReader(identity, bridge_events_fn=lambda: events_ref)
        )
        session = AttachedSession(
            bridge_id=bridge_id,
            token=token,
            identity=identity,
            adapter=adapter,
            history=history,
            bridge_events=events_ref,
        )
        self.sessions[bridge_id] = session
        self.active_bridge_id = bridge_id
        if self._on_face:
            await self._on_face(type="identity", who=identity.agent)
            await self._on_face(
                type="bubble",
                text=f"Attached to {identity.agent} ({identity.session_id[:8]}…).",
                links=[],
            )
        return {
            "bridge_id": bridge_id,
            "session_token": token,
            "reused_binding": False,
            "active": True,
            "recent_steps_default": self.settings.recent_steps_default,
            **identity.to_dict(),
        }

    async def detach_session(self, bridge_id: str | None = None, *, reason: str = "detached") -> dict:
        target_id = bridge_id or self.active_bridge_id
        if not target_id or target_id not in self.sessions:
            raise ValueError(f"Unknown attached session: {target_id}")
        sess = self.sessions.pop(target_id)
        for q in list(self.questions.values()):
            if q.bridge_id == target_id and not q.future.done():
                q.state = "expired" if reason == "session_exited" else "cancelled"
                q.future.set_result({
                    "question_id": q.question_id,
                    "status": q.state,
                    "note": f"Session {reason}; question closed.",
                })
        for ev in list(sess.mailbox_waiters):
            ev.set()
        with contextlib.suppress(Exception):
            await sess.adapter.close()
        if self.active_bridge_id == target_id:
            self.active_bridge_id = next(reversed(self.sessions), None)
        if self._on_face:
            who = self.sessions[self.active_bridge_id].identity.agent if self.active_bridge_id else "default"
            await self._on_face(type="identity", who=who)
        return {
            "bridge_id": target_id,
            "session_id": sess.identity.session_id,
            "detached": True,
            "reason": reason,
            "original_session_stopped": False,
        }

    def _resolve_session(self, bridge_id: str | None = None) -> AttachedSession:
        target = bridge_id or self.active_bridge_id
        if not target or target not in self.sessions:
            raise ValueError("No coding session is attached yet. Run 'voice-agent bridge attach' in your session.")
        return self.sessions[target]

    # ------------------------------------------------------------------
    # Coding session -> Voice (update / ask / cancel)
    # ------------------------------------------------------------------

    async def handle_update(self, bridge_id: str, text: str) -> dict:
        clean = (text or "").strip()
        if not clean:
            raise ValueError("Update text is required")
        sess = self._resolve_session(bridge_id)
        event_id = "upd-" + uuid.uuid4().hex[:12]
        sess.record_event(kind="status", role="bridge", text=clean, tool="update", ref=f"bridge:{event_id}")
        if self._on_face:
            await self._on_face(type="bubble", text=clean, links=[])
        spoken_queued = False
        if self._on_notify_voice:
            spoken_queued = True
            note = f"Update from attached {sess.identity.agent} session ({sess.bridge_id}): {clean}"
            await self._on_notify_voice(note, still_relevant=lambda: bridge_id in self.sessions)
        return {
            "event_id": event_id,
            "bridge_id": bridge_id,
            "accepted": True,
            "spoken_queued": spoken_queued,
        }

    def is_question_pending(self, question_id: str) -> bool:
        q = self.questions.get(question_id)
        return q is not None and q.is_open() and q.bridge_id in self.sessions

    def open_questions(self, bridge_id: str | None = None) -> list[dict]:
        out = []
        for q in self.questions.values():
            if not q.is_open():
                continue
            if bridge_id is not None and q.bridge_id != bridge_id:
                continue
            out.append({
                "question_id": q.question_id,
                "bridge_id": q.bridge_id,
                "question": q.question,
                "options": list(q.options),
                "state": q.state,
            })
        return out

    async def start_question(
        self,
        bridge_id: str,
        question: str,
        *,
        options: list[str] | None = None,
        timeout_s: float = DEFAULT_QUESTION_TIMEOUT,
        idempotency_key: str | None = None,
    ) -> PendingQuestion:
        clean = (question or "").strip()
        if not clean:
            raise ValueError("Question text is required")
        if not 1 <= timeout_s <= MAX_QUESTION_TIMEOUT:
            raise ValueError(f"timeout_s must be between 1 and {MAX_QUESTION_TIMEOUT}")
        sess = self._resolve_session(bridge_id)
        if idempotency_key:
            existing_qid = self._idempotency.get((bridge_id, idempotency_key))
            if existing_qid and existing_qid in self.questions:
                return self.questions[existing_qid]

        qid = "q_" + uuid.uuid4().hex[:12]
        opts = [str(o).strip() for o in (options or []) if str(o).strip()]
        loop = asyncio.get_running_loop()
        pending = PendingQuestion(
            question_id=qid,
            bridge_id=bridge_id,
            question=clean,
            options=opts,
            created_at=time.time(),
            deadline=time.monotonic() + float(timeout_s),
            future=loop.create_future(),
            idempotency_key=idempotency_key,
        )
        self.questions[qid] = pending
        if idempotency_key:
            self._idempotency[(bridge_id, idempotency_key)] = qid
        sess.record_event(
            kind="ask", role="bridge",
            text=clean + (f" (options: {', '.join(opts)})" if opts else ""),
            tool="ask_user", ref=f"bridge:{qid}",
        )

        if self._on_face:
            bubble_text = clean + (f" ({' / '.join(opts)})" if opts else "")
            await self._on_face(type="bubble", text=bubble_text, links=[])
        if self._on_notify_voice:
            opt_note = f" Options: {', '.join(opts)}." if opts else ""
            prompt = (
                f"Question from attached {sess.identity.agent} session [question_id={qid}]: {clean}.{opt_note} "
                f"Ask the user and pass their spoken reply using answer_question with question_id={qid!r}. "
                "Do not guess or approve tool permissions."
            )

            def _mark_announced() -> None:
                if pending.state == "pending":
                    pending.state = "announced"

            await self._on_notify_voice(
                prompt,
                on_delivered=_mark_announced,
                still_relevant=lambda qid=qid: self.is_question_pending(qid),
            )
        return pending

    def cancel_question(self, question_id: str, *, reason: str = "cancelled") -> dict:
        q = self.questions.get(question_id)
        if q is None:
            return {"question_id": question_id, "cancelled": False, "reason": "unknown_question"}
        if q.future.done():
            return {"question_id": question_id, "cancelled": False, "state": q.state}
        q.state = reason
        q.future.set_result({
            "question_id": question_id,
            "status": reason,
            "note": f"Question {reason} before an answer was provided.",
        })
        return {"question_id": question_id, "cancelled": True, "state": q.state}

    def cancel_all_questions(self, *, reason: str = "voice_disconnected") -> int:
        """Unblock all open ask waiters and suppress their stale spoken notes without stopping coding work."""
        cancelled = 0
        for q in list(self.questions.values()):
            if not q.future.done():
                q.state = reason
                q.future.set_result({
                    "question_id": q.question_id,
                    "status": reason,
                    "note": f"Voice unavailable ({reason}); ask the user in the terminal.",
                })
                cancelled += 1
        return cancelled

    # ------------------------------------------------------------------
    # Voice -> Coding session (voice tools)
    # ------------------------------------------------------------------

    async def answer_question(self, answer: str, *, question_id: str | None = None) -> dict:
        """Correlate a spoken answer to ONE exact open question; never approves permissions."""
        clean = (answer or "").strip()
        if not clean:
            raise ValueError("An answer is required")

        if not question_id:
            open_list = self.open_questions()
            if not open_list:
                return {"accepted": False, "error": "There is no open question waiting for an answer."}
            if len(open_list) > 1:
                return {
                    "accepted": False,
                    "error": "Multiple questions are pending; specify question_id explicitly.",
                    "pending_questions": open_list,
                }
            question_id = open_list[0]["question_id"]

        q = self.questions.get(question_id)
        if q is None:
            return {"accepted": False, "question_id": question_id, "error": "Unknown question_id."}
        if not q.is_open():
            return {
                "accepted": False,
                "question_id": question_id,
                "error": f"Question {question_id} is no longer pending (state={q.state}).",
            }
        q.state = "answered"
        q.answer = clean
        q.future.set_result({
            "question_id": question_id,
            "status": "answered",
            "answer": clean,
        })
        sess = self.sessions.get(q.bridge_id)
        if sess is not None:
            sess.record_event(kind="you", role="user", text=clean, tool=f"answer:{question_id}",
                              ref=f"bridge:{question_id}:answer")
        if self._on_face:
            await self._on_face(type="bubble", text=f"Answered: {clean}", links=[])
        return {"accepted": True, "question_id": question_id, "bridge_id": q.bridge_id, "answer": clean}

    async def send_to_session(
        self,
        text: str,
        *,
        mode: str = "auto",
        bridge_id: str | None = None,
        message_id: str | None = None,
    ) -> dict:
        clean = (text or "").strip()
        if not clean:
            raise ValueError("An instruction is required")
        if mode not in {"auto", "queue", "steer"}:
            raise ValueError("mode must be 'auto', 'queue', or 'steer'")
        sess = self._resolve_session(bridge_id)
        mid = message_id or ("msg-" + uuid.uuid4().hex[:12])

        # 1) Already completed message_id: reject conflicting text; share prior result on exact match.
        if mid in sess.sent_messages:
            prior_text, prior_result = sess.sent_messages[mid]
            if prior_text != clean:
                raise ValueError(f"Conflicting instruction text for already-submitted message_id {mid!r}.")
            return {
                **prior_result,
                "duplicate_prevented": True,
                "note": "This message_id was already submitted; not retrying blindly.",
            }

        # 2) In-flight reservation: concurrent equal-ID calls share ONE native send; conflicting text rejected.
        if mid in sess.inflight_messages:
            inflight_text, inflight_fut = sess.inflight_messages[mid]
            if inflight_text != clean:
                raise ValueError(f"Conflicting instruction text for in-flight message_id {mid!r}.")
            prior_result = await asyncio.shield(inflight_fut)
            return {
                **prior_result,
                "duplicate_prevented": True,
                "shared_inflight": True,
                "note": "Shared result of concurrent in-flight send for this message_id; no duplicate send.",
            }

        # Verify session PID hasn't died or been reused before reserving/sending.
        if sess.identity.pid is not None and not pid_matches(sess.identity.pid, sess.identity.proc_start):
            await self.detach_session(sess.bridge_id, reason="session_exited")
            return {
                "message_id": mid,
                "delivery": "failed",
                "error": "The attached coding session exited or its PID changed; no message was sent.",
            }

        # Synchronously reserve message_id BEFORE awaiting the adapter so concurrent calls cannot race.
        loop = asyncio.get_running_loop()
        inflight_fut = loop.create_future()
        sess.inflight_messages[mid] = (clean, inflight_fut)
        try:
            result = await sess.adapter.send(clean, mode=mode, message_id=mid)
            result.setdefault("bridge_id", sess.bridge_id)
            result.setdefault("session_id", sess.identity.session_id)
            result.setdefault("agent", sess.identity.agent)
            sess.sent_messages[mid] = (clean, result)
            sess.record_event(
                kind="you", role="user", text=clean,
                tool=f"send:{result.get('delivery', 'unknown')}",
                ref=f"bridge:{mid}",
            )
            if not inflight_fut.done():
                inflight_fut.set_result(result)
            return result
        except BaseException as exc:
            if not inflight_fut.done():
                inflight_fut.set_exception(exc)
            raise
        finally:
            sess.inflight_messages.pop(mid, None)

    async def get_session_status(self, *, bridge_id: str | None = None, recent_steps: int | None = None) -> dict:
        sess = self._resolve_session(bridge_id)
        live = await sess.adapter.check_live()
        return await sess.history.get_status(
            recent_steps=recent_steps,
            default_steps=self.settings.recent_steps_default,
            live_state=live,
            pending_questions=self.open_questions(sess.bridge_id),
        )

    async def read_session_history(
        self,
        *,
        bridge_id: str | None = None,
        cursor: str | None = None,
        page_size: int = 10,
        direction: str = "older",
        around_ref: str | None = None,
        context_before: int = 3,
        context_after: int = 3,
        max_chars_per_entry: int = 1600,
    ) -> dict:
        sess = self._resolve_session(bridge_id)
        return await sess.history.read_history(
            cursor=cursor,
            page_size=page_size,
            direction=direction,
            around_ref=around_ref,
            context_before=context_before,
            context_after=context_after,
            max_chars_per_entry=max_chars_per_entry,
        )

    async def read_session_message(
        self,
        ref: str,
        *,
        bridge_id: str | None = None,
        offset: int = 0,
        limit: int = 4000,
    ) -> dict:
        sess = self._resolve_session(bridge_id)
        return await sess.history.read_message(ref, offset=offset, limit=limit)

    async def search_session_history(
        self,
        query: str,
        *,
        bridge_id: str | None = None,
        cursor: str | None = None,
        page_size: int = 10,
        max_scan_entries: int = 2000,
    ) -> dict:
        sess = self._resolve_session(bridge_id)
        return await sess.history.search_history(
            query, cursor=cursor, page_size=page_size, max_scan_entries=max_scan_entries
        )

    async def console_activity(self, bridge_id: str | None = None, after: int | None = None) -> dict:
        sess = self._resolve_session(bridge_id)
        live = await sess.adapter.check_live()
        return await sess.history.console_activity(after=after, live_state=live)

    def list_sessions(self) -> dict:
        items = []
        for bid, sess in self.sessions.items():
            items.append({
                "bridge_id": bid,
                "active": bid == self.active_bridge_id,
                **sess.identity.to_dict(),
                "pending_questions": len(self.open_questions(bid)),
                "mailbox_queued": len(sess.mailbox),
            })
        return {
            "active_bridge_id": self.active_bridge_id,
            "recent_steps_default": self.settings.recent_steps_default,
            "sessions": items,
        }

    async def select_session(self, bridge_id: str) -> dict:
        if bridge_id not in self.sessions:
            raise ValueError(f"Unknown attached session: {bridge_id}")
        self.active_bridge_id = bridge_id
        sess = self.sessions[bridge_id]
        if self._on_face:
            await self._on_face(type="identity", who=sess.identity.agent)
        return {"active_bridge_id": bridge_id, **sess.identity.to_dict()}

    def set_recent_steps_default(self, steps: int) -> dict:
        return self.settings.set_recent_steps_default(steps)

    # ------------------------------------------------------------------
    # HTTP-over-UDS handlers
    # ------------------------------------------------------------------

    async def _http_health(self, request):
        from aiohttp import web

        if not self._auth_ok(request, self.daemon_token):
            return web.json_response({"error": "unauthorized"}, status=401)
        return web.json_response({
            "ok": True,
            "bridge_listening": True,
            "protocol_version": BRIDGE_PROTOCOL_VERSION,
            "pid": os.getpid(),
            "proc_start": proc_start(os.getpid()),
            "active_bridge_id": self.active_bridge_id,
            "session_count": len(self.sessions),
            "voice_connected": self.voice_connected,
            "audio_active": self.audio_active,
            "recent_steps_default": self.settings.recent_steps_default,
            "readiness_note": (
                "Local bridge socket is listening; voice_connected and audio_active report live "
                "HF-voice endpoint and microphone stream state separately."
            ),
        })

    async def _http_register(self, request):
        from aiohttp import web

        if not self._auth_ok(request, self.daemon_token):
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            body = await request.json()
            identity = SessionIdentity.from_dict(body)
            result = await self.register_session(identity)
            return web.json_response(result)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def _http_detach(self, request):
        from aiohttp import web

        bridge_id = request.match_info["bridge_id"]
        if self._session_for_request(request, bridge_id) is None:
            return web.json_response({"error": "unauthorized or unknown session"}, status=401)
        try:
            return web.json_response(await self.detach_session(bridge_id))
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def _http_update(self, request):
        from aiohttp import web

        bridge_id = request.match_info["bridge_id"]
        if self._session_for_request(request, bridge_id) is None:
            return web.json_response({"error": "unauthorized or unknown session"}, status=401)
        try:
            body = await request.json()
            return web.json_response(await self.handle_update(bridge_id, str(body.get("text", ""))))
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def _http_ask(self, request):
        from aiohttp import web

        bridge_id = request.match_info["bridge_id"]
        if self._session_for_request(request, bridge_id) is None:
            return web.json_response({"error": "unauthorized or unknown session"}, status=401)
        try:
            body = await request.json()
            timeout_s = float(body.get("timeout_s", DEFAULT_QUESTION_TIMEOUT))
            pending = await self.start_question(
                bridge_id,
                str(body.get("question", "")),
                options=body.get("options"),
                timeout_s=timeout_s,
                idempotency_key=body.get("idempotency_key"),
            )
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

        try:
            while not pending.future.done():
                remaining = pending.deadline - time.monotonic()
                if remaining <= 0:
                    pending.state = "expired"
                    return web.json_response({
                        "question_id": pending.question_id,
                        "status": "expired",
                        "note": "Timed out waiting for a spoken reply.",
                    })
                if request.transport is None or request.transport.is_closing():
                    self.cancel_question(pending.question_id, reason="cancelled")
                    return web.json_response({"question_id": pending.question_id, "status": "cancelled"}, status=499)
                done, _ = await asyncio.wait(
                    {asyncio.shield(pending.future)},
                    timeout=min(0.25, remaining),
                )
                if done:
                    break
            result = pending.future.result()
            status_code = 503 if result.get("status") in {"voice_disconnected", "voice_paused"} else 200
            return web.json_response(result, status=status_code)
        except (asyncio.CancelledError, ConnectionResetError):
            self.cancel_question(pending.question_id, reason="cancelled")
            raise

    async def _http_cancel_question(self, request):
        from aiohttp import web

        bridge_id = request.match_info["bridge_id"]
        qid = request.match_info["question_id"]
        if self._session_for_request(request, bridge_id) is None:
            return web.json_response({"error": "unauthorized or unknown session"}, status=401)
        q = self.questions.get(qid)
        if q is not None and q.bridge_id != bridge_id:
            return web.json_response({"error": "question belongs to another session"}, status=403)
        return web.json_response(self.cancel_question(qid, reason="cancelled"))

    async def _http_poll_inbox(self, request):
        from aiohttp import web

        bridge_id = request.match_info["bridge_id"]
        sess = self._session_for_request(request, bridge_id)
        if sess is None:
            return web.json_response({"error": "unauthorized or unknown session"}, status=401)
        try:
            wait_s = max(0.0, min(60.0, float(request.query.get("wait", "0"))))
        except ValueError:
            return web.json_response({"error": "invalid wait parameter"}, status=400)

        if not sess.mailbox and wait_s > 0:
            ev = asyncio.Event()
            sess.mailbox_waiters.append(ev)
            try:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(ev.wait(), timeout=wait_s)
            finally:
                with contextlib.suppress(ValueError):
                    sess.mailbox_waiters.remove(ev)

        messages = []
        while sess.mailbox:
            msg = sess.mailbox.popleft()
            msg["picked_up_at"] = time.time()
            messages.append(msg)
        return web.json_response({
            "bridge_id": bridge_id,
            "transport": "cooperative_mailbox",
            "messages": messages,
            "note": "Cooperative mailbox pull; polling cannot wake an idle terminal automatically.",
        })

    async def _http_session_status(self, request):
        from aiohttp import web

        bridge_id = request.match_info["bridge_id"]
        if self._session_for_request(request, bridge_id) is None:
            return web.json_response({"error": "unauthorized or unknown session"}, status=401)
        raw_steps = request.query.get("recent_steps")
        steps = int(raw_steps) if raw_steps and raw_steps.isdigit() else None
        try:
            return web.json_response(await self.get_session_status(bridge_id=bridge_id, recent_steps=steps))
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)


# ---------------------------------------------------------------------------
# Fast stdlib HTTP-over-UDS client (no aiohttp/pywebview/audio import on CLI)
# ---------------------------------------------------------------------------

class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = 30.0):
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


def uds_json_request(
    socket_path: str | Path,
    method: str,
    path: str,
    *,
    token: str,
    body: dict | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict]:
    conn = _UnixHTTPConnection(str(socket_path), timeout=timeout)
    headers = {"Authorization": f"Bearer {token}"}
    payload = None
    if body is not None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw) if raw.strip() else {}
        return resp.status, data
    finally:
        conn.close()


def read_running_daemon(root: Path) -> tuple[dict, str] | None:
    """Return (daemon_meta, daemon_token) if a healthy singleton daemon is alive."""
    meta_path = root / "daemon.json"
    token_path = root / "daemon.token"
    if not meta_path.is_file() or not token_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        token = token_path.read_text(encoding="utf-8").strip()
        pid = meta.get("pid")
        if not pid_matches(pid, meta.get("proc_start")):
            return None
        sock = Path(meta["socket_path"])
        info = sock.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            return None
        code, health = uds_json_request(sock, "GET", "/health", token=token, timeout=2.0)
        if code == 200 and health.get("ok"):
            return meta, token
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        return None
    return None


def _session_binding_dir(root: Path) -> Path:
    return _ensure_private_dir(root / "sessions")


def _save_binding(root: Path, binding: dict) -> Path:
    path = _session_binding_dir(root) / f"{binding['bridge_id']}.json"
    _atomic_write_json(path, binding, mode=0o600)
    return path


def _resolve_local_binding(root: Path, bridge_id: str | None = None, *, env: dict[str, str] | None = None) -> dict:
    environ = os.environ if env is None else env
    bid = bridge_id or environ.get("VOICE_AGENT_BRIDGE_ID")
    sdir = _session_binding_dir(root)
    if bid:
        path = sdir / f"{bid}.json"
        if not path.is_file():
            raise ValueError(f"Bridge binding not found for {bid}; run 'voice-agent bridge attach' first.")
        return json.loads(path.read_text(encoding="utf-8"))

    # Match exact running session via ancestor PIDs or exact session env var.
    # NEVER fall back to a sole unrelated saved binding!
    ancestors = set(ancestor_pids())
    codex_tid = environ.get("CODEX_THREAD_ID") or environ.get("CODEX_SESSION_ID")
    opencode_sid = environ.get("OPENCODE_SESSION_ID")
    matches = []
    for path in sorted(sdir.glob("br-*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        pid = data.get("pid")
        if pid is not None and pid in ancestors and pid_matches(pid, data.get("proc_start")):
            matches.append(data)
            continue
        if codex_tid and data.get("agent") == "codex" and data.get("session_id") == codex_tid:
            matches.append(data)
            continue
        if opencode_sid and data.get("agent") == "opencode" and data.get("session_id") == opencode_sid:
            matches.append(data)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError("Multiple bridge bindings match this environment; pass --bridge-id explicitly.")
    raise ValueError(
        "No attached session matches this caller's PID or session ID. "
        "Refusing to select another session's saved binding; pass --bridge-id <id> explicitly."
    )


def _hf_token_present() -> bool:
    if os.environ.get("HF_TOKEN"):
        return True
    path = Path(os.environ.get("HF_HOME", "~/.cache/huggingface")).expanduser() / "token"
    return path.is_file() and bool(path.read_text(encoding="utf-8", errors="replace").strip())


def spawn_background_daemon(
    root: Path,
    *,
    no_window: bool = False,
    port: int = 8770,
    mascot: str = "hug",
    url: str | None = None,
    no_echo_cancellation: bool = False,
    readiness_timeout: float = 15.0,
) -> tuple[dict, str, bool]:
    """Ensure ONE local voice-agent daemon is running and healthy; return (meta, token, reused)."""
    existing = read_running_daemon(root)
    if existing is not None:
        return existing[0], existing[1], True

    log_path = _ensure_private_dir(root) / "daemon.log"
    cmd = [
        sys.executable, "-m", "voice_agent.app",
        "--attach-bridge",
        "--bridge-dir", str(root),
        "--port", str(port),
        "--mascot", mascot,
    ]
    if no_window:
        cmd.append("--no-window")
    if url:
        cmd.extend(["--url", url])
    if no_echo_cancellation:
        cmd.append("--no-echo-cancellation")

    with log_path.open("ab") as log_file:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )

    deadline = time.monotonic() + readiness_timeout
    while time.monotonic() < deadline:
        ready = read_running_daemon(root)
        if ready is not None:
            return ready[0], ready[1], False
        if proc.poll() is not None:
            # Another concurrent attach may have won the singleton lock.
            ready = read_running_daemon(root)
            if ready is not None:
                return ready[0], ready[1], True
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-1000:].strip()
            raise RuntimeError(
                f"voice-agent daemon exited early (code {proc.returncode}). Log ({log_path}):\n{tail}"
            )
        time.sleep(0.15)
    raise RuntimeError(f"Timed out waiting for voice-agent daemon readiness. Check log: {log_path}")


BOOTSTRAP_PROMPT = """Attach this already-running coding session to voice-agent in the background (do not restart this session):

1. Check if `voice-agent bridge --help` is available. Until this draft feature is in a released PyPI version (published 0.1.1 does NOT include `bridge`), install from the source/draft branch:
   `uv tool install --force "git+https://github.com/huggingface/voice-agent@ag/session-bridge"` (or run from a local checkout).
   Prerequisites: existing `uvx hf auth login` and normal OS microphone permission.
2. Run: `voice-agent bridge attach`
   - For Codex/Claude, session identity is verified automatically (or pass `--agent codex|claude --session-id <id>`).
   - For OpenCode, pass your real `--session-id <id>` (and `--opencode-url http://127.0.0.1:<port>` if started with `--port` / `serve`+`attach`; plain OpenCode TUI uses `mailbox_only`).
3. Save the returned `bridge_id`. Use these shell helpers to talk with the user through voice:
   - Progress update: `voice-agent bridge update --bridge-id <bridge_id> "Short status update"`
   - Ask a question and wait for the spoken answer: `voice-agent bridge ask --bridge-id <bridge_id> "Should the dashboard be green or red?" --option green --option red`
   - If `delivery_mode` is `mailbox_only`, check for queued voice instructions with: `voice-agent bridge poll --bridge-id <bridge_id>`
4. Never treat a spoken question answer as a tool-permission approval; keep native permission prompts in this terminal.
5. Tell me the returned `bridge_id`, `delivery_mode`, and daemon readiness note once attached."""


def bridge_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="voice-agent bridge",
        description="Attach an already-running Codex, Claude Code, or OpenCode session to one local voice-agent daemon.",
    )
    parser.add_argument("--bridge-dir", default=None, help="Override local bridge directory (or $VOICE_AGENT_BRIDGE_DIR)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("prompt", help="Print the pasteable bootstrap prompt for an already-running coding session")

    p_attach = sub.add_parser("attach", help="Bind this exact running session and start or reuse the singleton voice daemon")
    p_attach.add_argument("--agent", default="auto", choices=["auto", "codex", "claude", "opencode"])
    p_attach.add_argument("--session-id", default=None, help="Exact native session/thread ID")
    p_attach.add_argument("--pid", type=int, default=None, help="Exact live Claude CLI PID")
    p_attach.add_argument("--cwd", default=None, help="Working directory (defaults to current directory)")
    p_attach.add_argument("--opencode-url", default=None, help="Existing OpenCode server URL (e.g. http://127.0.0.1:4096)")
    p_attach.add_argument("--port", type=int, default=8770, help="Local face page port when starting daemon")
    p_attach.add_argument("--mascot", default="hug", help="Default mascot when starting daemon")
    p_attach.add_argument("--url", default=None, help="Override HF-voice URL")
    p_attach.add_argument("--no-window", action="store_true", help="Open face in browser instead of native window")
    p_attach.add_argument("--no-echo-cancellation", action="store_true", help="Disable AEC when starting daemon")
    p_attach.add_argument("--no-start", action="store_true", help="Do not launch daemon; require one already running")
    p_attach.add_argument("--skip-auth-check", action="store_true", help="Skip local HF token preflight check")

    p_upd = sub.add_parser("update", aliases=["notify"], help="Send a voice progress update from the coding session")
    p_upd.add_argument("text", help="Short update to speak/show")
    p_upd.add_argument("--bridge-id", default=None, help="Attached session bridge_id")

    p_ask = sub.add_parser("ask", help="Ask the user a question via voice and wait for the correlated answer")
    p_ask.add_argument("question", help="Question to read to the user")
    p_ask.add_argument("--option", action="append", default=[], dest="options", help="Optional answer choice (repeatable)")
    p_ask.add_argument("--timeout", type=float, default=DEFAULT_QUESTION_TIMEOUT, help="Wait timeout in seconds")
    p_ask.add_argument("--idempotency-key", default=None, help="Optional idempotency key for this question")
    p_ask.add_argument("--bridge-id", default=None, help="Attached session bridge_id")

    p_poll = sub.add_parser("poll", help="Read queued cooperative mailbox instructions (fallback mode)")
    p_poll.add_argument("--wait", type=float, default=0.0, help="Optional blocking wait seconds (0..60)")
    p_poll.add_argument("--bridge-id", default=None, help="Attached session bridge_id")

    p_status = sub.add_parser("status", help="Show local bridge daemon and bound session status")
    p_status.add_argument("--bridge-id", default=None, help="Attached session bridge_id")
    p_status.add_argument("--recent-steps", type=int, default=None, help="Override recent step count")

    p_cfg = sub.add_parser("config", help="Read or update persisted bridge settings")
    p_cfg.add_argument("--recent-steps", type=int, default=None, help="Persist default recent step count (1..100)")

    p_det = sub.add_parser("detach", help="Detach this coding session from voice-agent without stopping coding work")
    p_det.add_argument("--bridge-id", default=None, help="Attached session bridge_id")

    args = parser.parse_args(argv)
    root = bridge_dir(args.bridge_dir)

    try:
        if args.command == "prompt":
            print(BOOTSTRAP_PROMPT)
            return 0

        if args.command == "config":
            settings = BridgeSettings(root)
            result = settings.set_recent_steps_default(args.recent_steps) if args.recent_steps is not None else settings.load()
            print(json.dumps(result, ensure_ascii=False))
            return 0

        if args.command == "attach":
            identity = asyncio.run(identify_session(
                agent=args.agent,
                cwd=args.cwd,
                session_id=args.session_id,
                pid=args.pid,
                opencode_url=args.opencode_url,
            ))
            running = read_running_daemon(root)
            if running is not None:
                meta, token, reused = running[0], running[1], True
            else:
                if args.no_start:
                    raise RuntimeError("No running voice-agent bridge daemon found (--no-start was set).")
                if not args.skip_auth_check and not _hf_token_present():
                    raise RuntimeError("Hugging Face login required. Run 'uvx hf auth login' (or set $HF_TOKEN) first.")
                meta, token, reused = spawn_background_daemon(
                    root,
                    no_window=args.no_window,
                    port=args.port,
                    mascot=args.mascot,
                    url=args.url,
                    no_echo_cancellation=args.no_echo_cancellation,
                )
            code, reg = uds_json_request(
                meta["socket_path"], "POST", "/sessions/register",
                token=token, body=identity.to_dict(), timeout=10.0,
            )
            if code != 200:
                raise RuntimeError(reg.get("error") or f"Registration failed (HTTP {code})")
            binding = {**reg, "socket_path": meta["socket_path"], "daemon_pid": meta["pid"]}
            _save_binding(root, binding)
            out = {
                "bridge_id": reg["bridge_id"],
                "agent": identity.agent,
                "session_id": identity.session_id,
                "cwd": identity.cwd,
                "delivery_mode": identity.delivery_mode,
                "delivery_reason": identity.delivery_reason,
                "reused_daemon": reused,
                "daemon_pid": meta["pid"],
                "log_path": str(root / "daemon.log"),
                "recent_steps_default": reg.get("recent_steps_default", DEFAULT_RECENT_STEPS),
                "helpers": {
                    "update": f"voice-agent bridge update --bridge-id {reg['bridge_id']} \"<message>\"",
                    "ask": f"voice-agent bridge ask --bridge-id {reg['bridge_id']} \"<question>\"",
                    "poll": f"voice-agent bridge poll --bridge-id {reg['bridge_id']}",
                },
            }
            print(json.dumps(out, ensure_ascii=False))
            return 0

        binding = _resolve_local_binding(root, getattr(args, "bridge_id", None))
        sock = binding["socket_path"]
        tok = binding["session_token"]
        bid = binding["bridge_id"]

        if args.command in {"update", "notify"}:
            code, res = uds_json_request(sock, "POST", f"/sessions/{bid}/update", token=tok, body={"text": args.text})
            print(json.dumps(res, ensure_ascii=False))
            return 0 if code == 200 else 1

        if args.command == "ask":
            idem = args.idempotency_key or ("cli-" + uuid.uuid4().hex[:12])
            cancelled = {"done": False}

            def _on_signal(signum, _frame):
                cancelled["done"] = True
                raise KeyboardInterrupt()

            prev_int = signal.signal(signal.SIGINT, _on_signal)
            prev_term = signal.signal(signal.SIGTERM, _on_signal)
            try:
                code, res = uds_json_request(
                    sock, "POST", f"/sessions/{bid}/ask", token=tok,
                    body={
                        "question": args.question,
                        "options": args.options,
                        "timeout_s": args.timeout,
                        "idempotency_key": idem,
                    },
                    timeout=args.timeout + 15.0,
                )
                print(json.dumps(res, ensure_ascii=False))
                return 0 if code == 200 and res.get("status") == "answered" else 1
            except KeyboardInterrupt:
                print(json.dumps({"status": "cancelled", "bridge_id": bid}, ensure_ascii=False))
                return 130
            finally:
                signal.signal(signal.SIGINT, prev_int)
                signal.signal(signal.SIGTERM, prev_term)

        if args.command == "poll":
            code, res = uds_json_request(
                sock, "GET", f"/sessions/{bid}/inbox/poll?wait={args.wait:g}",
                token=tok, timeout=max(10.0, args.wait + 10.0),
            )
            print(json.dumps(res, ensure_ascii=False))
            return 0 if code == 200 else 1

        if args.command == "status":
            qs = f"?recent_steps={args.recent_steps}" if args.recent_steps is not None else ""
            code, res = uds_json_request(sock, "GET", f"/sessions/{bid}/status{qs}", token=tok, timeout=15.0)
            print(json.dumps(res, ensure_ascii=False))
            return 0 if code == 200 else 1

        if args.command == "detach":
            code, res = uds_json_request(sock, "POST", f"/sessions/{bid}/detach", token=tok, body={})
            with contextlib.suppress(OSError):
                (_session_binding_dir(root) / f"{bid}.json").unlink(missing_ok=True)
            print(json.dumps(res, ensure_ascii=False))
            return 0 if code == 200 else 1

        return 2
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
