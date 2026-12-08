"""Exact existing-session identification and version-guarded native delivery adapters.

All adapters follow strict ownership rules:
- Never spawn a parallel resume process against saved history.
- Never guess an ambiguous target from cwd or latest session.
- Always keep queued, accepted, processed, ambiguous and failed states distinct.
- Always detach without killing or interrupting the user's original coding session.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time
from urllib.parse import quote
import uuid


UUID_CHECK = uuid.UUID


def _valid_uuid(value: str | None) -> bool:
    if not value or not isinstance(value, str):
        return False
    try:
        UUID_CHECK(value)
        return True
    except ValueError:
        return False


def _linux_proc_stat(pid: int) -> tuple[int, str] | None:
    """Return (ppid, starttime_ticks) from /proc/<pid>/stat on Linux."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    end = raw.rfind(")")
    if end < 0:
        return None
    fields = raw[end + 2:].split()
    # After "(comm) ": fields[0]=state (field 3), fields[1]=ppid (field 4),
    # fields[19]=starttime (field 22).
    if len(fields) < 20:
        return None
    try:
        return int(fields[1]), fields[19]
    except ValueError:
        return None


def proc_start(pid: int) -> str | None:
    """Return an OS-consistent process start identity for PID-reuse verification.

    Linux returns /proc/<pid>/stat field 22 ticks (matching Claude Code 2.1.331+ on Linux).
    macOS/BSD returns `ps -o lstart=` in UTC (matching Claude Desktop/Code on macOS).
    """
    if not isinstance(pid, int) or pid <= 0:
        return None
    if sys.platform.startswith("linux"):
        info = _linux_proc_stat(pid)
        return info[1] if info else None
    try:
        out = subprocess.check_output(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            stderr=subprocess.DEVNULL,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
            text=True,
            timeout=3,
        ).strip()
        return out or None
    except (OSError, subprocess.SubprocessError):
        return None


def proc_start_lstart(pid: int) -> str | None:
    """Fallback lstart string lookup for cross-format comparisons."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        out = subprocess.check_output(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            stderr=subprocess.DEVNULL,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
            text=True,
            timeout=3,
        ).strip()
        return out or None
    except (OSError, subprocess.SubprocessError):
        return None


def pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def pid_matches(pid: int | None, expected_start: str | None) -> bool:
    """Verify that pid is alive and matches the recorded start time (anti-PID-reuse)."""
    if not isinstance(pid, int) or pid <= 0 or not pid_alive(pid):
        return False
    if not expected_start:
        return True
    actual = proc_start(pid)
    if actual == expected_start:
        return True
    # Claude builds may record UTC lstart strings even on Linux in older builds.
    if sys.platform.startswith("linux") and not str(expected_start).isdigit():
        return proc_start_lstart(pid) == expected_start
    return False


def ancestor_pids(start_pid: int | None = None, limit: int = 32) -> list[int]:
    """Walk from start_pid (default current PID) upward through parent PIDs."""
    pid = os.getpid() if start_pid is None else start_pid
    seen, chain = set(), []
    while pid > 1 and pid not in seen and len(chain) < limit:
        seen.add(pid)
        chain.append(pid)
        if sys.platform.startswith("linux"):
            info = _linux_proc_stat(pid)
            if not info:
                break
            pid = info[0]
        else:
            try:
                raw = subprocess.check_output(
                    ["ps", "-o", "ppid=", "-p", str(pid)],
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=3,
                ).strip()
                pid = int(raw)
            except (OSError, ValueError, subprocess.SubprocessError):
                break
    return chain


@dataclass
class SessionIdentity:
    """Exact bound target for an already-running coding session."""

    agent: str  # "codex" | "claude" | "opencode"
    session_id: str
    cwd: str
    delivery_mode: str  # "native_codex_daemon" | "native_claude_peer" | "native_opencode_server" | "mailbox_only"
    delivery_reason: str = ""
    pid: int | None = None
    proc_start: str | None = None
    endpoint: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "agent": self.agent,
            "session_id": self.session_id,
            "cwd": self.cwd,
            "delivery_mode": self.delivery_mode,
            "delivery_reason": self.delivery_reason,
            "pid": self.pid,
            "proc_start": self.proc_start,
            "endpoint": dict(self.endpoint),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "SessionIdentity":
        return cls(
            agent=str(data["agent"]),
            session_id=str(data["session_id"]),
            cwd=str(data["cwd"]),
            delivery_mode=str(data["delivery_mode"]),
            delivery_reason=str(data.get("delivery_reason", "")),
            pid=data.get("pid"),
            proc_start=data.get("proc_start"),
            endpoint=dict(data.get("endpoint") or {}),
        )


def claude_config_root(override: str | Path | None = None) -> Path:
    if override is not None:
        return Path(override).expanduser()
    return Path(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude")).expanduser()


def codex_home_root(override: str | Path | None = None) -> Path:
    if override is not None:
        return Path(override).expanduser()
    return Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()


def codex_daemon_socket(codex_home: Path | None = None) -> Path:
    return codex_home_root(codex_home) / "app-server-control" / "app-server-control.sock"


def _check_private_socket(path: Path) -> bool:
    try:
        resolved = path.resolve()
        info = resolved.lstat()
        parent = resolved.parent.stat()
        return (
            stat.S_ISSOCK(info.st_mode)
            and info.st_uid == os.getuid()
            and not (info.st_mode & 0o077)
            and parent.st_uid == os.getuid()
            and not (parent.st_mode & 0o077)
            and not resolved.parent.is_symlink()
        )
    except OSError:
        return False


def _claude_peer_key_path(config_root: Path, pid: int, sock: Path) -> Path:
    candidates = [
        config_root / "sessions" / f"{pid}.{hashlib.sha256(str(p).encode()).hexdigest()}.key"
        for p in (sock, sock.resolve())
    ]
    return next((p for p in candidates if p.exists()), candidates[0])


def read_claude_cross_session_policy(config_root: Path, cwd: str | None = None) -> str:
    """Read Claude Code crossSessionInbound policy (accept|hold|refuse|default)."""
    paths = [config_root / "settings.json", config_root / "settings.local.json"]
    if cwd:
        base = Path(cwd)
        paths.extend([base / ".claude" / "settings.json", base / ".claude" / "settings.local.json"])
    policy = "default"
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        val = data.get("crossSessionInbound")
        if val in {"accept", "hold", "refuse"}:
            policy = val
    return policy


def _load_claude_session_record(config_root: Path, pid: int) -> dict | None:
    path = config_root / "sessions" / f"{pid}.json"
    if not path.is_file() or path.is_symlink():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if data.get("pid") != pid or not _valid_uuid(data.get("sessionId")):
        return None
    if not pid_matches(pid, data.get("procStart")):
        return None
    return data


def identify_claude_session(
    *,
    cwd: str,
    session_id: str | None = None,
    pid: int | None = None,
    config_root: Path | None = None,
    ancestors: list[int] | None = None,
) -> SessionIdentity:
    """Identify the exact already-running Claude CLI session without guessing."""
    root = claude_config_root(config_root)
    record = None
    if pid is not None:
        record = _load_claude_session_record(root, pid)
        if record is None:
            raise ValueError(f"No live Claude session registry found for PID {pid}")
        if session_id and record.get("sessionId") != session_id:
            raise ValueError("Claude session_id does not match the live PID registry")
    elif session_id is not None:
        if not _valid_uuid(session_id):
            raise ValueError("Claude session_id must be a valid UUID")
        matches = []
        sdir = root / "sessions"
        if sdir.is_dir():
            for path in sorted(sdir.glob("*.json")):
                if not path.stem.isdigit():
                    continue
                rec = _load_claude_session_record(root, int(path.stem))
                if rec and rec.get("sessionId") == session_id:
                    matches.append(rec)
        if len(matches) > 1:
            raise ValueError("Multiple live Claude processes share that session_id; pass --pid explicitly")
        if len(matches) == 1:
            record = matches[0]
        else:
            return SessionIdentity(
                agent="claude",
                session_id=session_id,
                cwd=str(Path(cwd).expanduser().resolve()),
                delivery_mode="mailbox_only",
                delivery_reason="No live Claude session inbox found for this session_id; using cooperative mailbox only.",
                endpoint={"config_root": str(root)},
            )
    else:
        chain = ancestor_pids() if ancestors is None else ancestors
        for candidate in chain:
            rec = _load_claude_session_record(root, candidate)
            if rec is not None:
                record = rec
                break
        if record is None:
            raise ValueError(
                "Could not identify an exact running Claude Code session from ancestor PIDs. "
                "Refusing to guess from cwd; pass --session-id (and --pid if live)."
            )

    sid = record["sessionId"]
    rec_cwd = str(Path(record.get("cwd") or cwd).expanduser().resolve())
    rec_pid = int(record["pid"])
    rec_start = record.get("procStart")
    sock_raw = record.get("messagingSocketPath")
    policy = read_claude_cross_session_policy(root, rec_cwd)
    endpoint = {
        "config_root": str(root),
        "entrypoint": record.get("entrypoint") or "cli",
        "peer_protocol": record.get("peerProtocol"),
        "messaging_socket_path": sock_raw,
        "cross_session_policy": policy,
    }
    if policy == "refuse":
        return SessionIdentity(
            agent="claude",
            session_id=sid,
            cwd=rec_cwd,
            delivery_mode="mailbox_only",
            delivery_reason="Claude crossSessionInbound is set to 'refuse'; native push disabled, using cooperative mailbox.",
            pid=rec_pid,
            proc_start=rec_start,
            endpoint=endpoint,
        )
    if record.get("peerProtocol") == 1 and sock_raw and _check_private_socket(Path(sock_raw)):
        key_path = _claude_peer_key_path(root, rec_pid, Path(sock_raw))
        if key_path.is_file() and not key_path.is_symlink():
            return SessionIdentity(
                agent="claude",
                session_id=sid,
                cwd=rec_cwd,
                delivery_mode="native_claude_peer",
                delivery_reason=(
                    "Native Claude CLI peer inbox verified (peerProtocol=1; "
                    f"crossSessionInbound={policy})."
                ),
                pid=rec_pid,
                proc_start=rec_start,
                endpoint=endpoint,
            )
    return SessionIdentity(
        agent="claude",
        session_id=sid,
        cwd=rec_cwd,
        delivery_mode="mailbox_only",
        delivery_reason="Claude live peer socket or key file unavailable; using cooperative mailbox.",
        pid=rec_pid,
        proc_start=rec_start,
        endpoint=endpoint,
    )


async def probe_codex_daemon_loaded_threads(socket_path: Path, timeout: float = 4.0) -> list[str]:
    """Read-only probe of the running Codex app-server daemon over UDS WebSocket."""
    import aiohttp

    if not socket_path.exists():
        raise FileNotFoundError(f"Codex daemon socket not found: {socket_path}")
    if not _check_private_socket(socket_path):
        raise PermissionError("Codex daemon socket permissions are unsupported")

    connector = aiohttp.UnixConnector(path=str(socket_path.resolve()))
    async with aiohttp.ClientSession(connector=connector) as session:
        async with asyncio.timeout(timeout):
            async with session.ws_connect("http://localhost/", heartbeat=None) as ws:
                await ws.send_json({
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "clientInfo": {"name": "hf_voice_agent_bridge", "version": "0.1.1"},
                        "capabilities": {"experimentalApi": True},
                    },
                })
                while True:
                    msg = await ws.receive_json()
                    if msg.get("id") == 1 and "method" not in msg:
                        if "error" in msg:
                            raise RuntimeError(msg["error"].get("message", "Codex initialize failed"))
                        break
                await ws.send_json({"method": "initialized", "params": {}})
                loaded: list[str] = []
                cursor = None
                req_id = 2
                for _ in range(16):
                    params = {"cursor": cursor} if cursor else {}
                    await ws.send_json({"id": req_id, "method": "thread/loaded/list", "params": params})
                    while True:
                        msg = await ws.receive_json()
                        if msg.get("id") == req_id and "method" not in msg:
                            if "error" in msg:
                                raise RuntimeError(msg["error"].get("message", "thread/loaded/list failed"))
                            res = msg.get("result") or {}
                            loaded.extend(str(t) for t in (res.get("data") or []))
                            cursor = res.get("nextCursor")
                            break
                    req_id += 1
                    if not cursor:
                        break
                return loaded


async def identify_codex_session(
    *,
    cwd: str,
    session_id: str | None = None,
    codex_home: Path | None = None,
    socket_path: Path | None = None,
    loaded_probe=None,
    env: dict[str, str] | None = None,
) -> SessionIdentity:
    """Identify an exact running Codex session and verify live daemon ownership.

    Never resumes saved history on a fresh app-server; if the thread is not loaded
    in the existing daemon, explicitly degrades to mailbox_only.
    """
    environ = os.environ if env is None else env
    home = codex_home_root(codex_home)
    sock = socket_path or codex_daemon_socket(home)
    resolved_cwd = str(Path(cwd).expanduser().resolve())
    tid = session_id or environ.get("CODEX_THREAD_ID") or environ.get("CODEX_SESSION_ID")
    if not tid:
        raise ValueError(
            "Could not identify an exact Codex thread (CODEX_THREAD_ID unset and --session-id omitted). "
            "Refusing to guess from cwd or latest session."
        )
    if not _valid_uuid(tid):
        raise ValueError(f"Codex thread_id must be a valid UUID, got: {tid!r}")

    probe = loaded_probe or probe_codex_daemon_loaded_threads
    endpoint = {"codex_home": str(home), "socket_path": str(sock)}
    try:
        loaded = await probe(sock)
    except Exception as exc:
        return SessionIdentity(
            agent="codex",
            session_id=tid,
            cwd=resolved_cwd,
            delivery_mode="mailbox_only",
            delivery_reason=f"Codex shared app-server daemon unreachable ({exc}); using cooperative mailbox only.",
            endpoint=endpoint,
        )
    if tid in loaded:
        return SessionIdentity(
            agent="codex",
            session_id=tid,
            cwd=resolved_cwd,
            delivery_mode="native_codex_daemon",
            delivery_reason="Verified thread is loaded in the existing Codex app-server daemon.",
            endpoint=endpoint,
        )
    return SessionIdentity(
        agent="codex",
        session_id=tid,
        cwd=resolved_cwd,
        delivery_mode="mailbox_only",
        delivery_reason=(
            "Thread is not currently loaded in the shared Codex daemon (for example --no-daemon "
            "or an older standalone TUI). Refusing parallel resume; using cooperative mailbox only."
        ),
        endpoint=endpoint,
    )


async def identify_opencode_session(
    *,
    cwd: str,
    session_id: str | None = None,
    opencode_url: str | None = None,
    env: dict[str, str] | None = None,
    http_client_factory=None,
) -> SessionIdentity:
    """Identify an OpenCode session using an explicit real session ID.

    Plain interactive OpenCode TUI opens no external server socket; it still requires
    the caller's real session ID (never invents a synthetic opencode-local-* ID or
    guesses a single active session that may belong to another caller).
    Never spawns a second `opencode serve` against saved history.
    """
    environ = os.environ if env is None else env
    resolved_cwd = str(Path(cwd).expanduser().resolve())
    url = (opencode_url or environ.get("VOICE_AGENT_OPENCODE_URL") or "").strip().rstrip("/")
    sid = (session_id or environ.get("OPENCODE_SESSION_ID") or "").strip()

    if not sid:
        raise ValueError(
            "OpenCode attach requires an explicit --session-id (real OpenCode session ID). "
            "Refusing to invent a synthetic session ID or guess from active server sessions."
        )

    if not url:
        return SessionIdentity(
            agent="opencode",
            session_id=sid,
            cwd=resolved_cwd,
            delivery_mode="mailbox_only",
            delivery_reason=(
                "No reachable OpenCode server URL provided (plain OpenCode TUI exposes no listener). "
                "Using cooperative mailbox only; cannot wake an idle terminal or read live TUI history."
            ),
            endpoint={},
        )

    import httpx

    password = environ.get("OPENCODE_SERVER_PASSWORD")
    auth = (environ.get("OPENCODE_SERVER_USERNAME", "opencode"), password) if password else None
    client = http_client_factory(url, auth) if http_client_factory else httpx.AsyncClient(
        base_url=url, auth=auth, timeout=5.0
    )
    try:
        health_resp = await client.get("/global/health")
        health_resp.raise_for_status()
        health = health_resp.json()
        if not health.get("healthy"):
            raise RuntimeError("OpenCode server reported unhealthy")
        version = str(health.get("version") or "unknown")

        sess_resp = await client.get(f"/session/{sid}")
        if sess_resp.status_code == 404:
            raise ValueError(f"OpenCode server {url} does not own session {sid}")
        sess_resp.raise_for_status()
        sess_data = sess_resp.json() if sess_resp.content else {}
        if not isinstance(sess_data, dict) or sess_data.get("id") != sid:
            raise ValueError("OpenCode server returned a session ID that does not match the requested session")
        confirmed_sid = sid
        sess_cwd = (sess_data.get("directory") if isinstance(sess_data, dict) else None) or resolved_cwd

        return SessionIdentity(
            agent="opencode",
            session_id=confirmed_sid,
            cwd=str(Path(sess_cwd).expanduser().resolve()),
            delivery_mode="native_opencode_server",
            delivery_reason=f"Verified live OpenCode server {url} (v{version}) owns session {confirmed_sid}.",
            endpoint={"server_url": url, "server_version": version},
        )
    finally:
        await client.aclose()


async def identify_session(
    *,
    agent: str = "auto",
    cwd: str | None = None,
    session_id: str | None = None,
    pid: int | None = None,
    opencode_url: str | None = None,
    codex_home: Path | None = None,
    claude_config: Path | None = None,
    env: dict[str, str] | None = None,
    ancestors: list[int] | None = None,
    codex_loaded_probe=None,
    opencode_client_factory=None,
) -> SessionIdentity:
    """Detect and bind the exact already-running session; never guess on ambiguity."""
    resolved_cwd = str(Path(cwd or os.getcwd()).expanduser().resolve())
    environ = os.environ if env is None else env
    choice = (agent or "auto").strip().lower()
    if choice not in {"auto", "codex", "claude", "opencode"}:
        raise ValueError("agent must be auto, codex, claude, or opencode")

    if choice == "claude":
        return identify_claude_session(
            cwd=resolved_cwd, session_id=session_id, pid=pid,
            config_root=claude_config, ancestors=ancestors,
        )
    if choice == "codex":
        return await identify_codex_session(
            cwd=resolved_cwd, session_id=session_id, codex_home=codex_home,
            loaded_probe=codex_loaded_probe, env=environ,
        )
    if choice == "opencode":
        return await identify_opencode_session(
            cwd=resolved_cwd, session_id=session_id, opencode_url=opencode_url,
            env=environ, http_client_factory=opencode_client_factory,
        )

    # A nested CLI can inherit another harness's session environment. Never
    # select it ahead of a verified live Claude ancestor or another explicit route.
    codex_signal = bool(environ.get("CODEX_THREAD_ID") or environ.get("CODEX_SESSION_ID"))
    opencode_signal = bool(opencode_url or environ.get("VOICE_AGENT_OPENCODE_URL"))
    if codex_signal or opencode_signal:
        try:
            claude_signal = identify_claude_session(
                cwd=resolved_cwd, pid=pid, config_root=claude_config, ancestors=ancestors,
            )
        except (ValueError, OSError):
            claude_signal = None
        if int(codex_signal) + int(opencode_signal) + int(claude_signal is not None) > 1:
            raise ValueError("Ambiguous coding-session identity; pass --agent and the intended session ID explicitly")

    # Auto-detection is safe only when the caller supplies one consistent signal.
    if environ.get("CODEX_THREAD_ID") or environ.get("CODEX_SESSION_ID"):
        return await identify_codex_session(
            cwd=resolved_cwd, session_id=session_id, codex_home=codex_home,
            loaded_probe=codex_loaded_probe, env=environ,
        )
    if opencode_url or environ.get("VOICE_AGENT_OPENCODE_URL"):
        return await identify_opencode_session(
            cwd=resolved_cwd, session_id=session_id, opencode_url=opencode_url,
            env=environ, http_client_factory=opencode_client_factory,
        )
    try:
        return identify_claude_session(
            cwd=resolved_cwd, session_id=session_id, pid=pid,
            config_root=claude_config, ancestors=ancestors,
        )
    except ValueError:
        pass
    raise ValueError(
        "Could not auto-detect an exact running Codex, Claude Code, or OpenCode session. "
        "Pass --agent and --session-id (and --opencode-url for server-backed OpenCode) explicitly."
    )


# ---------------------------------------------------------------------------
# Native delivery adapters (all detach_on_stop = True; never stop user work)
# ---------------------------------------------------------------------------

class BaseDeliveryAdapter:
    detach_on_stop = True

    def __init__(self, identity: SessionIdentity):
        self.identity = identity
        self._closed = False

    async def send(self, text: str, *, mode: str = "auto", message_id: str | None = None) -> dict:
        raise NotImplementedError

    async def check_live(self) -> dict:
        return {"alive": True, "state": "unknown", "status_source": "unavailable"}

    async def close(self) -> None:
        self._closed = True


class MailboxFallbackAdapter(BaseDeliveryAdapter):
    """Cooperative mailbox fallback for sessions without a reachable live push endpoint."""

    def __init__(self, identity: SessionIdentity, enqueue_fn):
        super().__init__(identity)
        self._enqueue = enqueue_fn

    async def send(self, text: str, *, mode: str = "auto", message_id: str | None = None) -> dict:
        mid = message_id or ("msg-" + uuid.uuid4().hex[:12])
        self._enqueue({"message_id": mid, "text": text, "created_at": time.time(), "mode": mode})
        return {
            "message_id": mid,
            "delivery": "queued",
            "transport": "cooperative_mailbox",
            "wakes_idle_session": False,
            "note": (
                "Queued in the local bridge mailbox only. This session has no verified live push "
                "endpoint, so it will not wake an idle terminal automatically; the coding session "
                "must poll the mailbox to read it."
            ),
        }

    async def check_live(self) -> dict:
        if self.identity.pid is not None:
            alive = pid_matches(self.identity.pid, self.identity.proc_start)
            return {
                "alive": alive,
                "state": "unknown" if alive else "exited",
                "status_source": "history_only" if alive else "live",
            }
        return {"alive": True, "state": "unknown", "status_source": "history_only"}


class NativeRequestRejected(RuntimeError):
    """An explicit native RPC error response, rather than lost delivery confirmation."""


class CodexDaemonAdapter(BaseDeliveryAdapter):
    """Version-guarded Codex app-server daemon delivery over UDS WebSocket.

    Verifies the exact thread is loaded in the existing daemon before every send.
    Never calls thread/resume on an unloaded thread (refuses parallel resume).
    """

    def __init__(self, identity: SessionIdentity, *, ws_opener=None, queue_runner=None):
        super().__init__(identity)
        self._ws_opener = ws_opener
        self._queue_runner = queue_runner

    @property
    def socket_path(self) -> Path:
        raw = self.identity.endpoint.get("socket_path")
        if raw:
            return Path(raw)
        return codex_daemon_socket(self.identity.endpoint.get("codex_home"))

    @contextlib.asynccontextmanager
    async def _connect(self, timeout: float = 10.0):
        if self._ws_opener is not None:
            async with self._ws_opener(self.socket_path, timeout) as ws:
                yield ws
            return
        import aiohttp

        if not _check_private_socket(self.socket_path):
            raise RuntimeError("Codex daemon socket is missing or has unsupported permissions")
        connector = aiohttp.UnixConnector(path=str(self.socket_path.resolve()))
        async with aiohttp.ClientSession(connector=connector) as session:
            async with session.ws_connect("http://localhost/", timeout=timeout, heartbeat=None) as ws:
                yield ws

    async def _rpc(self, ws, req_id: int, method: str, params: dict, timeout: float = 10.0) -> dict:
        await ws.send_json({"id": req_id, "method": method, "params": params})
        async with asyncio.timeout(timeout):
            while True:
                msg = await ws.receive_json()
                if msg.get("id") == req_id and "method" not in msg:
                    if "error" in msg:
                        err = msg["error"]
                        raise NativeRequestRejected(f"Codex {method} failed: {err.get('message', err)}")
                    return msg.get("result") or {}

    async def _init_and_verify_loaded(self, ws) -> tuple[int, dict]:
        await self._rpc(ws, 1, "initialize", {
            "clientInfo": {"name": "hf_voice_agent_bridge", "version": "0.1.1"},
            "capabilities": {"experimentalApi": True},
        })
        await ws.send_json({"method": "initialized", "params": {}})
        req_id = 2
        loaded: list[str] = []
        cursor = None
        for _ in range(16):
            params = {"cursor": cursor} if cursor else {}
            res = await self._rpc(ws, req_id, "thread/loaded/list", params)
            req_id += 1
            loaded.extend(str(t) for t in (res.get("data") or []))
            cursor = res.get("nextCursor")
            if not cursor:
                break
        if self.identity.session_id not in loaded:
            raise RuntimeError(
                "Bound Codex thread is no longer loaded in the owning daemon. "
                "Refusing to resume a parallel copy."
            )
        read_res = await self._rpc(ws, req_id, "thread/read", {
            "threadId": self.identity.session_id,
            "includeTurns": True,
        })
        req_id += 1
        return req_id, read_res.get("thread") or {}

    async def check_live(self) -> dict:
        try:
            async with self._connect(timeout=4.0) as ws:
                _, thread = await self._init_and_verify_loaded(ws)
            status = (thread.get("status") or {}).get("type", "unknown")
            mapped = {"idle": "idle", "active": "busy", "systemError": "failed"}.get(status, "unknown")
            return {"alive": True, "state": mapped, "status_source": "live", "raw_status": status}
        except Exception as exc:
            return {"alive": False, "state": "disconnected", "status_source": "unavailable", "error": str(exc)}

    async def send(self, text: str, *, mode: str = "auto", message_id: str | None = None) -> dict:
        mid = message_id or ("cx-" + uuid.uuid4().hex[:12])
        subscribed = False
        effectful_sent = False
        try:
            async with self._connect(timeout=10.0) as ws:
                req_id, thread = await self._init_and_verify_loaded(ws)
                status = (thread.get("status") or {}).get("type", "unknown")
                turns_list = thread.get("turns") or []
                active_turn = next(
                    (t for t in reversed(turns_list) if t.get("status") == "inProgress"),
                    None,
                )

                if status == "active" and mode == "queue":
                    return await self._queue_via_cli(text, mid)

                await self._rpc(ws, req_id, "thread/resume", {"threadId": self.identity.session_id})
                req_id += 1
                subscribed = True

                try:
                    if status == "active":
                        turn_id = (active_turn or {}).get("id") or (active_turn or {}).get("turnId")
                        if mode == "steer" and turn_id:
                            effectful_sent = True
                            await self._rpc(ws, req_id, "turn/steer", {
                                "threadId": self.identity.session_id,
                                "expectedTurnId": turn_id,
                                "input": [{"type": "text", "text": text}],
                                "clientUserMessageId": mid,
                            })
                            return {
                                "message_id": mid,
                                "delivery": "accepted",
                                "transport": "native_codex_daemon",
                                "detail": "steered_active_turn",
                                "expected_turn_id": turn_id,
                                "note": "Accepted by Codex daemon into active turn (not yet completed).",
                            }
                        return await self._queue_via_cli(text, mid)

                    if status == "idle":
                        effectful_sent = True
                        res = await self._rpc(ws, req_id, "turn/start", {
                            "threadId": self.identity.session_id,
                            "input": [{"type": "text", "text": text}],
                            "clientUserMessageId": mid,
                        })
                        turn_id = (res.get("turn") or {}).get("id")
                        return {
                            "message_id": mid,
                            "delivery": "accepted",
                            "transport": "native_codex_daemon",
                            "detail": "started_turn",
                            "turn_id": turn_id,
                            "note": "Turn accepted by Codex daemon (execution in progress).",
                        }

                    return {
                        "message_id": mid,
                        "delivery": "failed",
                        "transport": "native_codex_daemon",
                        "error": f"Codex thread status is {status!r}; no message was sent.",
                    }
                finally:
                    if subscribed:
                        with contextlib.suppress(Exception):
                            await self._rpc(ws, req_id + 1, "thread/unsubscribe",
                                            {"threadId": self.identity.session_id}, timeout=2.0)
        except Exception as exc:
            if effectful_sent and not isinstance(exc, NativeRequestRejected):
                return {
                    "message_id": mid,
                    "delivery": "ambiguous",
                    "transport": "native_codex_daemon",
                    "error": (
                        f"Connection/reply lost after submitting to Codex daemon ({exc}). "
                        "Inspect the session before retrying."
                    ),
                }
            return {
                "message_id": mid,
                "delivery": "failed",
                "transport": "native_codex_daemon",
                "error": str(exc),
            }

    async def _queue_via_cli(self, text: str, mid: str) -> dict:
        if self._queue_runner is not None:
            try:
                code, out, err = await self._queue_runner(self.identity.session_id, text)
            except TimeoutError:
                return {
                    "message_id": mid,
                    "delivery": "ambiguous",
                    "transport": "native_codex_daemon",
                    "error": "Timed out waiting for codex queue helper; inspect the session before retrying.",
                }
        else:
            exe = shutil.which("codex")
            if not exe:
                return {
                    "message_id": mid,
                    "delivery": "failed",
                    "transport": "native_codex_daemon",
                    "error": "codex CLI not found on PATH for queueing behind an active turn.",
                }
            proc = await asyncio.create_subprocess_exec(
                exe, "queue", "--thread", self.identity.session_id, "--message", text,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                cwd=self.identity.cwd,
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15)
            except TimeoutError:
                # Reap ONLY our spawned helper subprocess; never stop the user's Codex session.
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
                return {
                    "message_id": mid,
                    "delivery": "ambiguous",
                    "transport": "native_codex_daemon",
                    "error": "Timed out waiting for codex queue helper (helper reaped); inspect session before retrying.",
                }
            code = proc.returncode
            out = stdout.decode(errors="replace").strip()
            err = stderr.decode(errors="replace").strip()
        if code != 0:
            return {
                "message_id": mid,
                "delivery": "failed",
                "transport": "native_codex_daemon",
                "error": err or out or f"codex queue exited with code {code}",
            }
        return {
            "message_id": mid,
            "delivery": "queued",
            "transport": "native_codex_daemon",
            "detail": "queued_for_next_turn",
            "note": "Queued behind the active Codex turn; not yet processed.",
        }


class ClaudeCliPeerAdapter(BaseDeliveryAdapter):
    """Native Claude CLI peer inbox delivery (peerProtocol=1), respecting receipts & policy.

    Reuses the exact same authenticated peer framing as `voice_agent.jobs.claude_app.PeerInbox`,
    extended to interactive CLI sessions (`entrypoint="cli"`) and Linux/macOS `procStart`.
    """

    receipt_timeout = 5.0

    def __init__(self, identity: SessionIdentity, *, config_root: Path | None = None):
        super().__init__(identity)
        raw_root = config_root or identity.endpoint.get("config_root")
        self.config_root = claude_config_root(raw_root)

    def _live_peer_record(self) -> dict | None:
        if self.identity.pid is None:
            return None
        rec = _load_claude_session_record(self.config_root, self.identity.pid)
        if not rec or rec.get("sessionId") != self.identity.session_id:
            return None
        if self.identity.proc_start and rec.get("procStart") != self.identity.proc_start:
            return None
        if rec.get("peerProtocol") != 1:
            return None
        return rec

    async def check_live(self) -> dict:
        rec = self._live_peer_record()
        if rec is None:
            return {"alive": False, "state": "disconnected", "status_source": "unavailable"}
        raw = str(rec.get("status") or "unknown")
        mapped = {"idle": "idle", "busy": "busy", "shell": "busy", "waiting": "waiting"}.get(raw, raw)
        return {"alive": True, "state": mapped, "status_source": "live", "raw_status": raw}

    async def send(self, text: str, *, mode: str = "auto", message_id: str | None = None) -> dict:
        mid = message_id or ("cc-msg-" + uuid.uuid4().hex[:16])
        if mode == "steer":
            # Claude peer inbox does not expose mid-turn live steering; be honest.
            note_prefix = "Live mid-turn steering is not exposed by Claude CLI peer inbox; using next-turn delivery. "
        else:
            note_prefix = ""

        policy = read_claude_cross_session_policy(self.config_root, self.identity.cwd)
        if policy == "refuse":
            return {
                "message_id": mid,
                "delivery": "failed",
                "transport": "native_claude_peer",
                "error": "Claude crossSessionInbound is set to 'refuse'; no message was sent.",
            }

        peer = self._live_peer_record()
        if peer is None:
            return {
                "message_id": mid,
                "delivery": "failed",
                "transport": "native_claude_peer",
                "error": "Bound Claude CLI session is no longer live or PID/procStart changed; no message was sent.",
            }

        sock = Path(peer.get("messagingSocketPath") or "")
        if not _check_private_socket(sock):
            return {
                "message_id": mid,
                "delivery": "failed",
                "transport": "native_claude_peer",
                "error": "Claude peer inbox socket is missing or has unsupported permissions.",
            }

        key_path = _claude_peer_key_path(self.config_root, int(peer["pid"]), sock)
        try:
            kinfo = key_path.lstat()
            if not stat.S_ISREG(kinfo.st_mode) or kinfo.st_uid != os.getuid() or kinfo.st_mode & 0o077:
                raise RuntimeError("Claude peer key file permissions are unsupported")
            key = json.loads(key_path.read_text(encoding="utf-8"))
            if not key.get("peerToken") or key.get("procStart") != peer.get("procStart"):
                raise RuntimeError("Claude peer authentication changed; no message was sent")
        except Exception as exc:
            return {
                "message_id": mid,
                "delivery": "failed",
                "transport": "native_claude_peer",
                "error": str(exc),
            }

        receipts: asyncio.Queue[str] = asyncio.Queue()
        expected_from = "uds:" + quote(str(sock), safe=":/.-_")
        reply_sock = sock.parent / (uuid.uuid4().hex[:16] + ".sock")
        reply_inode = None
        server = None
        clients: set[asyncio.StreamWriter] = set()

        async def _on_receipt(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            clients.add(writer)
            try:
                while line := await reader.readline():
                    frame = json.loads(line)
                    if (
                        frame.get("type") == "control"
                        and frame.get("action") == "peer_message_status"
                        and frame.get("orig_msg_id") == mid
                        and frame.get("from") == expected_from
                        and frame.get("status") in {"held", "delivered", "denied", "expired"}
                    ):
                        await receipts.put(frame["status"])
            except (OSError, ValueError):
                pass
            finally:
                clients.discard(writer)
                writer.close()

        effectful_written = False
        try:
            server = await asyncio.start_unix_server(_on_receipt, path=str(reply_sock), limit=65536)
            os.chmod(reply_sock, 0o600)
            reply_inode = reply_sock.lstat().st_ino
            address = "uds:" + quote(str(reply_sock), safe=":/.-_")
            content = (
                f'<cross-session-message from="{address}" from-name="Voice agent" from-mode="default">\n'
                f"Voice request {mid}:\n{text}\n</cross-session-message>"
            )
            _, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(sock)), 3.0)
            try:
                frames = [
                    {"type": "auth", "token": key["peerToken"]},
                    {
                        "type": "user",
                        "message": {"role": "user", "content": content},
                        "from": address,
                        "priority": "next",
                        "msgV": 1,
                        "msg_id": mid,
                    },
                ]
                effectful_written = True
                writer.write(b"".join((json.dumps(f, ensure_ascii=False) + "\n").encode() for f in frames))
                await asyncio.wait_for(writer.drain(), 3.0)
            finally:
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()

            # Wait briefly for immediate peer_message_status receipt (delivered/held/denied/expired).
            try:
                receipt = await asyncio.wait_for(receipts.get(), timeout=self.receipt_timeout)
            except TimeoutError:
                return {
                    "message_id": mid,
                    "delivery": "ambiguous",
                    "transport": "native_claude_peer",
                    "note": (
                        note_prefix
                        + "Submitted to Claude peer inbox, but no receipt arrived yet. "
                        "Inspect the Claude session before retrying."
                    ),
                }

            if receipt == "delivered":
                busy = peer.get("status") in {"busy", "shell"}
                return {
                    "message_id": mid,
                    "delivery": "queued" if busy else "accepted",
                    "receipt": "delivered",
                    "transport": "native_claude_peer",
                    "note": (
                        note_prefix
                        + ("Delivered to Claude inbox; queued for next turn." if busy
                           else "Delivered to Claude inbox (not yet completed).")
                    ),
                }
            if receipt == "held":
                return {
                    "message_id": mid,
                    "delivery": "queued",
                    "receipt": "held",
                    "requires_user_action": True,
                    "transport": "native_claude_peer",
                    "note": note_prefix + "Held for approval in Claude Code; approve it there to deliver.",
                }
            return {
                "message_id": mid,
                "delivery": "failed",
                "receipt": receipt,
                "transport": "native_claude_peer",
                "error": f"Claude {receipt} the incoming peer message.",
            }
        except Exception as exc:
            if effectful_written and isinstance(exc, (TimeoutError, ConnectionError, OSError)):
                return {
                    "message_id": mid,
                    "delivery": "ambiguous",
                    "transport": "native_claude_peer",
                    "error": (
                        f"Transport error after writing to Claude peer inbox ({exc}). "
                        "Inspect Claude Code before retrying."
                    ),
                }
            return {
                "message_id": mid,
                "delivery": "failed",
                "transport": "native_claude_peer",
                "error": str(exc),
            }
        finally:
            if server is not None:
                server.close()
            for w in list(clients):
                w.close()
            await asyncio.gather(*(w.wait_closed() for w in list(clients)), return_exceptions=True)
            if server is not None:
                await server.wait_closed()
            if reply_inode is not None:
                with contextlib.suppress(FileNotFoundError):
                    if reply_sock.lstat().st_ino == reply_inode:
                        reply_sock.unlink()


class OpenCodeServerAdapter(BaseDeliveryAdapter):
    """Delivery adapter for an ALREADY-RUNNING server-backed OpenCode session.

    Never starts a new `opencode serve` or parallel `opencode run --session`.
    """

    def __init__(self, identity: SessionIdentity, *, env: dict[str, str] | None = None, http_client_factory=None):
        super().__init__(identity)
        self._env = os.environ if env is None else env
        self._client_factory = http_client_factory

    @property
    def server_url(self) -> str:
        url = str(self.identity.endpoint.get("server_url") or "").rstrip("/")
        if not url:
            raise RuntimeError("OpenCode server URL is missing")
        return url

    def _client(self):
        import httpx

        password = self._env.get("OPENCODE_SERVER_PASSWORD")
        auth = (self._env.get("OPENCODE_SERVER_USERNAME", "opencode"), password) if password else None
        if self._client_factory is not None:
            return self._client_factory(self.server_url, auth)
        return httpx.AsyncClient(base_url=self.server_url, auth=auth, timeout=10.0)

    async def check_live(self) -> dict:
        client = self._client()
        try:
            resp = await client.get("/session/status")
            resp.raise_for_status()
            statuses = resp.json() if resp.content else {}
            entry = statuses.get(self.identity.session_id) if isinstance(statuses, dict) else None
            if isinstance(entry, dict):
                kind = entry.get("type", "idle")
                state = "busy" if kind in {"busy", "retry"} else "idle"
            else:
                # Confirm session still exists on server.
                sresp = await client.get(f"/session/{self.identity.session_id}")
                if sresp.status_code == 404:
                    return {"alive": False, "state": "disconnected", "status_source": "unavailable"}
                sresp.raise_for_status()
                state = "idle"
            return {"alive": True, "state": state, "status_source": "live"}
        except Exception as exc:
            return {"alive": False, "state": "disconnected", "status_source": "unavailable", "error": str(exc)}
        finally:
            await client.aclose()

    async def send(self, text: str, *, mode: str = "auto", message_id: str | None = None) -> dict:
        import httpx

        mid = message_id or ("msg_" + uuid.uuid4().hex[:12])
        client = self._client()
        effectful_sent = False
        try:
            live = await self.check_live()
            if not live.get("alive"):
                return {
                    "message_id": mid,
                    "delivery": "failed",
                    "transport": "native_opencode_server",
                    "error": live.get("error") or "OpenCode server or session is unavailable.",
                }
            busy = live.get("state") == "busy"
            delivery_pref = "steer" if mode == "steer" else "queue"
            used_fallback = False

            # Prefer v2 /api/session/{id}/prompt (verified in OpenCode 1.19.6 OpenAPI)
            effectful_sent = True
            resp = await client.post(
                f"/api/session/{self.identity.session_id}/prompt",
                json={
                    "id": mid,
                    "prompt": {"parts": [{"type": "text", "text": text}]},
                    "delivery": delivery_pref,
                },
            )
            if resp.status_code in {404, 405}:
                # Older server without v2 /api/session/{id}/prompt: fall back to v1 prompt_async.
                # v1 prompt_async does NOT support native mid-turn steering; report honestly!
                used_fallback = True
                resp = await client.post(
                    f"/session/{self.identity.session_id}/prompt_async",
                    json={"parts": [{"type": "text", "text": text}]},
                )
            resp.raise_for_status()

            if used_fallback:
                delivery = "queued" if busy else "accepted"
                note = (
                    "Submitted via fallback /prompt_async (native mid-turn steering unavailable on this server)."
                    if mode == "steer"
                    else ("Queued via fallback /prompt_async." if busy else "Accepted via fallback /prompt_async.")
                )
                return {
                    "message_id": mid,
                    "delivery": delivery,
                    "transport": "native_opencode_server",
                    "detail": "opencode_prompt_async_fallback",
                    "steered": False,
                    "note": note,
                }

            delivery = "queued" if (busy and delivery_pref == "queue") else "accepted"
            return {
                "message_id": mid,
                "delivery": delivery,
                "transport": "native_opencode_server",
                "detail": f"opencode_{delivery_pref}",
                "note": (
                    "Queued behind the active OpenCode turn." if delivery == "queued"
                    else "Accepted by OpenCode server (execution in progress)."
                ),
            }
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            return {
                "message_id": mid,
                "delivery": "failed",
                "transport": "native_opencode_server",
                "error": f"Could not connect to OpenCode server ({exc}); no message was sent.",
            }
        except (TimeoutError, httpx.TransportError, ConnectionError, OSError) as exc:
            if effectful_sent:
                return {
                    "message_id": mid,
                    "delivery": "ambiguous",
                    "transport": "native_opencode_server",
                    "error": (
                        f"Response lost after submitting to OpenCode server ({type(exc).__name__}: {exc}). "
                        "Inspect the session before retrying."
                    ),
                }
            return {
                "message_id": mid,
                "delivery": "failed",
                "transport": "native_opencode_server",
                "error": str(exc),
            }
        except Exception as exc:
            return {
                "message_id": mid,
                "delivery": "failed",
                "transport": "native_opencode_server",
                "error": str(exc),
            }
        finally:
            await client.aclose()


def make_delivery_adapter(identity: SessionIdentity, *, enqueue_fn, **kwargs) -> BaseDeliveryAdapter:
    if identity.delivery_mode == "native_codex_daemon":
        return CodexDaemonAdapter(identity, **kwargs)
    if identity.delivery_mode == "native_claude_peer":
        return ClaudeCliPeerAdapter(identity, **kwargs)
    if identity.delivery_mode == "native_opencode_server":
        return OpenCodeServerAdapter(identity, **kwargs)
    return MailboxFallbackAdapter(identity, enqueue_fn)
