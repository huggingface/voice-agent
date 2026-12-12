"""Login failures need user action; offline peers must not trigger automatic retries."""

import asyncio
import sys

import aiohttp
from aiohttp import web
import pytest

from voice_agent import app as app_module
from voice_agent.app import App, HOSTED_HF_VOICE
from voice_agent.auth import AuthenticationError, check_auth_status, hf_token, require_hf_token
from voice_agent.face_server import FaceServer
from voice_agent.realtime import RealtimeSession
from voice_agent.tools import Tools


@pytest.fixture
def credentials(tmp_path, monkeypatch):
    for name in ("HF_TOKEN", "HF_TOKEN_PATH", "HF_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(name, raising=False)
    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    return cache


def test_token_locations_and_environment_precedence(credentials, tmp_path, monkeypatch):
    assert hf_token() is None
    saved = credentials / "huggingface" / "token"
    saved.parent.mkdir(parents=True)
    saved.write_text("cached-token\n")
    assert hf_token() == "cached-token"
    home = tmp_path / "hf-home"
    home.mkdir()
    (home / "token").write_text("home-token")
    monkeypatch.setenv("HF_HOME", str(home))
    assert hf_token() == "home-token"
    override = tmp_path / "custom-token"
    override.write_text("path-token")
    monkeypatch.setenv("HF_TOKEN_PATH", str(override))
    assert hf_token() == "path-token"
    monkeypatch.setenv("HF_TOKEN", " env-token\n")
    assert hf_token() == "env-token"
    monkeypatch.setenv("HF_TOKEN", " \n")
    assert hf_token() == "path-token"
    override.write_text("\n")
    assert hf_token() is None


def test_missing_hosted_login_stops_before_creating_app(credentials, monkeypatch):
    def must_not_start(*args, **kwargs):
        pytest.fail("The mascot, microphone and job manager must not start without login")

    monkeypatch.setattr(app_module, "App", must_not_start)
    monkeypatch.setattr(sys, "argv", ["hf-voice-agent", "--url", HOSTED_HF_VOICE])
    with pytest.raises(SystemExit) as exc:
        app_module.main()
    assert "uvx hf auth login" in str(exc.value)
    assert "uvx hf-voice-agent" in str(exc.value)


@pytest.mark.parametrize("url, needs_login", [
    (HOSTED_HF_VOICE, True),
    ("https://other.endpoints.huggingface.cloud/", False),
    ("http://127.0.0.1:8080", False),
    ("https://anonymous.example", False),
    ("https://public-demo.hf.space", False),
    ("wss://other.endpoints.huggingface.cloud/v1/realtime?token=signed", False),
    ("https://endpoints.huggingface.cloud.example", False),
])
def test_only_default_hosted_http_endpoint_requires_login(url, needs_login):
    if needs_login:
        with pytest.raises(AuthenticationError):
            require_hf_token(url, None)
    else:
        require_hf_token(url, None)
    require_hf_token(url, "fake-token")


@pytest.mark.parametrize("explicit", [False, True])
def test_custom_anonymous_cli_still_starts(credentials, tmp_path, monkeypatch, explicit):
    saved = tmp_path / "custom-token"
    saved.write_text("saved-HF-login")
    monkeypatch.setenv("HF_TOKEN_PATH", str(saved))
    if explicit:
        monkeypatch.setenv("HF_TOKEN", "custom-endpoint-token")
    started = []

    class AppWithoutDevices:
        def __init__(self, url, token, *args, **kwargs):
            started.append((url, token))
            self.face = type("Face", (), {"url": "http://unused/"})()

        async def run(self):
            started.append("running")

    class TimerWithoutBrowser:
        def __init__(self, *args):
            pass

        def start(self):
            pass

    monkeypatch.setattr(app_module, "App", AppWithoutDevices)
    monkeypatch.setattr(app_module.threading, "Timer", TimerWithoutBrowser)
    monkeypatch.setitem(sys.modules, "webview", None)
    monkeypatch.setattr(sys, "argv", ["hf-voice-agent", "--no-window", "--url", "http://localhost:8080"])
    app_module.main()
    assert started == [("http://localhost:8080", "custom-endpoint-token" if explicit else None), "running"]


@pytest.mark.parametrize("url, uses_saved", [
    (HOSTED_HF_VOICE, True),
    ("https://other.endpoints.huggingface.cloud/", True),
    ("wss://other.endpoints.huggingface.cloud/v1/realtime", True),
    ("http://other.endpoints.huggingface.cloud/", False),
    ("ws://other.endpoints.huggingface.cloud/v1/realtime", False),
    ("https://endpoints.huggingface.cloud.example/", False),
    ("https://not-endpoints.huggingface.cloud/", False),
    ("https://third-party.hf.space/", False),
    ("https://custom.example/", False),
])
def test_saved_login_is_scoped_to_secure_hf_endpoints(credentials, tmp_path, monkeypatch, url, uses_saved):
    saved = tmp_path / "hf-token"
    saved.write_text("saved-HF-login")
    monkeypatch.setenv("HF_TOKEN_PATH", str(saved))
    assert hf_token(url) == ("saved-HF-login" if uses_saved else None)


@pytest.mark.parametrize("explicit", [False, True])
def test_custom_endpoint_resume_does_not_pick_up_saved_hf_login(credentials, tmp_path, monkeypatch, explicit):
    saved = tmp_path / "hf-token"
    saved.write_text("saved-HF-login")
    monkeypatch.setenv("HF_TOKEN_PATH", str(saved))
    if explicit:
        monkeypatch.setenv("HF_TOKEN", "custom-endpoint-token")

    async def run():
        monkeypatch.setattr("voice_agent.tools.TOOLS_DIR", tmp_path / "tools")
        app = App("https://custom.example/", "rejected", jobs=object(), agents=[])
        app.paused = app._auth_failed = True
        app._awake.clear()
        await app._control({"type": "resume"})
        assert app.session.token == ("custom-endpoint-token" if explicit else None)
        assert not app.paused and app._awake.is_set()
        assert app.face.last["auth_status"] == {"type": "auth_status", "text": ""}

    asyncio.run(run())


@pytest.mark.parametrize("status", [401, 403])
def test_hosted_rejection_explains_login_and_access(status):
    with pytest.raises(AuthenticationError) as exc:
        check_auth_status(status, HOSTED_HF_VOICE)
    assert str(status) in str(exc.value)
    assert "uvx hf auth login" in str(exc.value)
    assert "access" in str(exc.value)
    assert "HF_TOKEN" in str(exc.value)


@pytest.mark.parametrize("phase", ["session", "queue", "websocket"])
@pytest.mark.parametrize("status", [401, 403])
def test_auth_errors_are_typed_even_with_non_json_bodies(phase, status):
    async def run():
        def rejected():
            return web.Response(status=status, text="private server body", content_type="text/html")

        async def session_post(request):
            if phase == "session":
                return rejected()
            if phase == "queue":
                return web.json_response({"state": "queued", "queue_id": "q"})
            return web.json_response({"connect_url": f"ws://127.0.0.1:{port}/realtime?token=private-grant"})

        server = web.Application()
        server.router.add_post("/session", session_post)
        server.router.add_get("/queue/q", lambda request: rejected())
        server.router.add_get("/realtime", lambda request: rejected())
        runner = web.AppRunner(server)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        client = RealtimeSession(f"http://127.0.0.1:{port}", None, Tools(), "brief", lambda *args: None)
        try:
            with pytest.raises(AuthenticationError) as exc:
                await asyncio.wait_for(client.run(), 5)
            message = str(exc.value)
            assert str(status) in message
            assert "private server body" not in message and "private-grant" not in message
            assert client.ws is None
        finally:
            await runner.cleanup()

    asyncio.run(run())


def test_transient_failure_retries_auth_failure_pauses_and_resume_reloads_login(credentials, tmp_path, monkeypatch):
    async def run():
        auth_paused, resumed = asyncio.Event(), asyncio.Event()
        calls, messages = [], []

        class Jobs:
            events = asyncio.Queue()
            closed = False

            def pending_notifications(self):
                return []

            async def close(self):
                self.closed = True

        class AudioWithoutDevices:
            cleared = False

            def __init__(self, *args, **kwargs):
                pass

            async def run(self):
                await asyncio.Future()

            def clear(self):
                self.cleared = True

        monkeypatch.setattr("voice_agent.audio.Audio", AudioWithoutDevices)
        monkeypatch.setattr("voice_agent.tools.TOOLS_DIR", tmp_path / "tools")
        jobs = Jobs()
        app = App(HOSTED_HF_VOICE, "rejected-token", jobs=jobs, agents=[])

        async def send(**msg):
            messages.append(msg)
            if msg["type"] == "auth_status" and app.paused:
                auth_paused.set()

        async def no_server():
            pass

        app.face.start = app.face.stop = no_server
        app.face.send = send

        async def connection():
            calls.append(app.session.token)
            if len(calls) == 1:
                raise ConnectionError("temporary network failure")
            if len(calls) == 2:
                check_auth_status(401, HOSTED_HF_VOICE)
            resumed.set()
            await asyncio.Future()

        app.session.run = connection
        task = asyncio.create_task(app.run())
        try:
            await asyncio.wait_for(auth_paused.wait(), 5)
            assert len(calls) == 2 and app.paused and app.audio.cleared
            assert not jobs.closed
            assert any("uvx hf auth login" in m.get("text", "") for m in messages)
            await app._control({"type": "resume"})  # no saved token yet: no anonymous retry
            assert app.paused and len(calls) == 2
            saved = credentials / "huggingface" / "token"
            saved.parent.mkdir(parents=True)
            saved.write_text("fresh-login")
            app.face.last["paused"] = {"type": "paused"}
            await app._control({"type": "resume"})
            await asyncio.wait_for(resumed.wait(), 1)
            assert calls == ["rejected-token", "rejected-token", "fresh-login"]
            assert not app.paused and not jobs.closed
            assert "paused" not in app.face.last
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert jobs.closed

    asyncio.run(run())


def test_auth_pause_and_hint_replay_if_the_window_connects_later():
    async def run():
        face = FaceServer(port=0)
        await face.start()
        try:
            permission = {"type": "bubble", "text": "Allow editing /site/index.html?", "links": [],
                          "ask": {"job_id": "j", "request_id": "q"}}
            await face.send(**permission)
            await face.send(type="paused")
            await face.send(type="auth_status", text="Sign in with uvx hf auth login")
            port = face._runner.addresses[0][1]
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(f"http://127.0.0.1:{port}/ws") as ws:
                    assert await ws.receive_json() == permission
                    assert await ws.receive_json() == {"type": "paused"}
                    assert await ws.receive_json() == {"type": "auth_status", "text": "Sign in with uvx hf auth login"}
        finally:
            await face.stop()

    asyncio.run(asyncio.wait_for(run(), 2))
