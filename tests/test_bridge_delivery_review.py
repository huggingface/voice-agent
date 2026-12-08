"""Independent offline checks of effectful-send ambiguity and exact native target identity."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
import aiohttp
import httpx
import pytest
from voice_agent.bridge_adapters import CodexDaemonAdapter, OpenCodeServerAdapter, SessionIdentity, identify_opencode_session, identify_session, proc_start

class Response:
    def __init__(self, data, status=200):
        self.data, self.status_code, self.content = data, status, b'{}'
    def json(self):
        return self.data
    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError('HTTP error', request=httpx.Request('GET', 'http://example.test'), response=httpx.Response(self.status_code))

@pytest.mark.parametrize('error_type', [httpx.ReadTimeout, httpx.WriteTimeout, httpx.WriteError, httpx.RemoteProtocolError])
def test_lost_native_transport_after_submit_is_ambiguous(error_type):
    class Client:
        async def get(self, path):
            return Response({'ses_exact': {'type': 'busy'}})
        async def post(self, path, **kwargs):
            raise error_type('transport failed after submitting request bytes')
        async def aclose(self):
            pass
    identity = SessionIdentity('opencode', 'ses_exact', '/tmp', 'native_opencode_server', endpoint={'server_url':'http://127.0.0.1:12345'})
    adapter = OpenCodeServerAdapter(identity, http_client_factory=lambda *_: Client())
    result = asyncio.run(adapter.send('make the dashboard green'))
    assert result['delivery'] == 'ambiguous', result

def test_native_server_cannot_substitute_another_session():
    class Client:
        async def get(self, path):
            if path == '/global/health':
                return Response({'healthy':True, 'version':'1.19.6'})
            return Response({'id':'ses_someone_else', 'directory':'/tmp'})
        async def aclose(self):
            pass
    with pytest.raises(ValueError, match='session|match|own'):
        asyncio.run(identify_opencode_session(cwd='/tmp', session_id='ses_requested', opencode_url='http://127.0.0.1:12345', env={}, http_client_factory=lambda *_:Client()))


def test_nested_claude_cannot_attach_to_inherited_codex_identity(tmp_path):
    sessions = tmp_path / 'sessions'
    sessions.mkdir()
    (sessions / f'{os.getpid()}.json').write_text(json.dumps({
        'pid': os.getpid(), 'procStart': proc_start(os.getpid()),
        'sessionId': '22222222-2222-2222-2222-222222222222', 'cwd': str(tmp_path),
    }))

    async def loaded(_socket):
        return ['11111111-1111-1111-1111-111111111111']

    with pytest.raises(ValueError, match='Ambiguous.*--agent'):
        asyncio.run(identify_session(
            cwd=str(tmp_path), claude_config=tmp_path, ancestors=[os.getpid()],
            env={'CODEX_THREAD_ID': '11111111-1111-1111-1111-111111111111'},
            codex_loaded_probe=loaded,
        ))


@pytest.mark.parametrize('failure', ['reset', 'disconnected', 'close_frame', 'rejected'])
def test_codex_lost_confirmation_differs_from_explicit_rejection(failure):
    thread_id = '11111111-1111-1111-1111-111111111111'

    class WebSocket:
        def __init__(self):
            self.replies = asyncio.Queue()

        async def send_json(self, request):
            method, rid = request.get('method'), request.get('id')
            if rid is None:
                return
            result = {}
            if method == 'thread/loaded/list':
                result = {'data': [thread_id]}
            elif method == 'thread/read':
                result = {'thread': {'id': thread_id, 'status': {'type': 'idle'}, 'turns': []}}
            elif method == 'turn/start':
                if failure == 'reset':
                    raise ConnectionResetError('connection lost after submitting')
                if failure == 'disconnected':
                    raise aiohttp.ServerDisconnectedError('Server disconnected')
                if failure == 'close_frame':
                    raise TypeError('Received message 8 is not WSMsgType.TEXT')
                await self.replies.put({'id': rid, 'error': {'message': 'Turn request rejected'}})
                return
            await self.replies.put({'id': rid, 'result': result})

        async def receive_json(self):
            return await self.replies.get()

    @asynccontextmanager
    async def open_socket(*_):
        yield WebSocket()

    async def run():
        identity = SessionIdentity('codex', thread_id, '/tmp', 'native_codex_daemon')
        result = await CodexDaemonAdapter(identity, ws_opener=open_socket).send('make the dashboard green')
        assert result['delivery'] == ('failed' if failure == 'rejected' else 'ambiguous'), result

    asyncio.run(run())


def test_audio_owner_is_held_until_stream_cleanup_finishes(tmp_path, monkeypatch):
    from voice_agent.app import App
    from voice_agent.bridge import AudioOwnerLock, SingletonLockError
    import voice_agent.audio

    monkeypatch.setenv('VOICE_AGENT_AUDIO_LOCK', str(tmp_path / 'audio.lock'))

    async def run():
        started, closing, allow_close = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class Audio:
            def __init__(self, *_args, **_kwargs):
                pass

            async def run(self):
                try:
                    started.set()
                    await asyncio.Future()
                finally:
                    closing.set()
                    await allow_close.wait()

        monkeypatch.setattr(voice_agent.audio, 'Audio', Audio)
        app = App('ws://unused.test', None, port=0, attach_bridge=True, bridge_dir=tmp_path / 'bridge')

        async def voice():
            await asyncio.Future()

        app.session.run = voice
        task = asyncio.create_task(app.run())
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        await asyncio.wait_for(closing.wait(), 1)
        contender = AudioOwnerLock()
        try:
            with pytest.raises(SingletonLockError):
                contender.acquire()
        finally:
            allow_close.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        contender.acquire()
        contender.release()

    asyncio.run(run())
