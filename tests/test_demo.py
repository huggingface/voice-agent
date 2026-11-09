"""Demo mode: a director speaks for the user over /demo/*, waits for turns, and the app keeps a timeline."""

import asyncio
import json
import struct

import numpy as np
from aiohttp import ClientSession, web

from voice_agent.app import App
from voice_agent.audio import mix
from voice_agent.demo import read_wav, wav_bytes


def float_wav(samples: np.ndarray, rate: int, channels: int = 1) -> bytes:
    data = samples.astype("<f4").tobytes()
    fmt = struct.pack("<HHIIHH", 3, channels, rate, rate * 4 * channels, 4 * channels, 32)
    return (b"RIFF" + struct.pack("<I", 4 + 8 + len(fmt) + 8 + len(data)) + b"WAVE"
            + b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(data)) + data)


def test_read_wav_converts_rate_channels_and_format():
    pcm = np.full(2400, 1000, np.int16).tobytes()  # 0.1 s at 24 kHz
    assert read_wav(wav_bytes(pcm, 24000), 24000) == pcm
    assert len(read_wav(wav_bytes(pcm, 24000), 16000)) == 1600 * 2  # resampled to 0.1 s at 16 kHz
    stereo = np.tile([0.5, -0.5], 480).astype(np.float32)  # 480 frames, channels cancel out
    assert not np.frombuffer(read_wav(float_wav(stereo, 48000, 2), 24000), np.int16).any()
    try:
        read_wav(b"not a wav", 24000)
        raise AssertionError("accepted a file that isn't a WAV")
    except ValueError:
        pass


def test_the_scripted_voice_is_mixed_in_but_does_not_move_the_mouth():
    agent = np.full(4, 30000, np.int16).tobytes()
    user = np.full(2, 10000, np.int16).tobytes()
    out = np.frombuffer(mix(agent, user, 12), np.int16)
    assert out.tolist() == [32767, 32767, 30000, 30000, 0, 0]  # summed, clipped, padded
    assert mix(agent, b"", 12) == agent + b"\0" * 4


class FakeWs:
    closed = False

    def __init__(self):
        self.sent = []

    async def send_str(self, data):
        self.sent.append(json.loads(data))


class FakeJobs:
    def __init__(self):
        self.jobs = [{"job_id": "a", "agent": "claude", "state": "running"}]

    async def get_status(self, job_id=None):
        return {"jobs": self.jobs}

    async def respond_to_request(self, job_id, request_id, answer):
        self.answered = (job_id, request_id, answer)


def make_app(tmp_path, jobs=None):
    app = App("ws://unused", None, jobs=jobs or FakeJobs(), agents=["claude"], demo=tmp_path)
    app.face.send = lambda **msg: asyncio.sleep(0)
    app.demo.settle = 0.2
    return app


def timeline(tmp_path):
    return [json.loads(line) for line in (tmp_path / "timeline.jsonl").read_text().splitlines()]


def test_say_streams_the_line_as_the_mic_and_logs_it(tmp_path):
    async def run():
        app = make_app(tmp_path)
        app.session.ws = FakeWs()
        played = []
        app.audio = type("A", (), {"busy": False, "play_user": lambda self, pcm: played.append(pcm),
                                   "play": lambda self, pcm: None, "clear": lambda self: None})()
        pcm = np.ones(int(app.rate * 0.1), np.int16).tobytes()  # 0.1 s
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        result = await app.demo.say(pcm, "hello", "01.wav")
        elapsed = loop.time() - t0
        assert played == [pcm]
        sent = b"".join(__import__("base64").b64decode(e["audio"]) for e in app.session.ws.sent)
        assert sent.startswith(pcm) and len(sent) == len(pcm) + int(app.rate * 1.0) * 2  # then 1 s of silence
        assert elapsed >= 1.0  # real-time pace, not a burst
        assert result["said"] == "hello" and result["line"] == 1
        [say] = timeline(tmp_path)
        assert say["kind"] == "say" and say["text"] == "hello" and abs(say["end"] - say["start"] - 0.1) < 0.002

        await app._mic(b"\1\0")  # the real microphone is off in a demo
        assert len(app.session.ws.sent) == len(sent) // (int(app.rate * 0.02) * 2)
    asyncio.run(run())


def test_say_refuses_while_the_session_is_down(tmp_path):
    async def run():
        app = make_app(tmp_path)
        try:
            await app.demo.say(b"\0\0", "hi")
            raise AssertionError("said a line with no voice session")
        except ConnectionError:
            pass
    asyncio.run(run())


def test_wait_for_turn_waits_for_the_reply_and_its_playback(tmp_path):
    async def run():
        app = make_app(tmp_path)
        demo, s = app.demo, app.session
        demo._said_at = __import__("time").time()

        async def agent_replies():
            await asyncio.sleep(0.3)
            s.responding = True
            app._on_voice_event("speaking", None)
            app._play(b"\0\0" * int(app.rate * 0.2))
            app._on_voice_event("said", "Sure, opening Pages.")
            await asyncio.sleep(0.3)
            s.responding = False
            app._on_voice_event("idle", None)

        task = asyncio.create_task(agent_replies())
        result = await demo.wait("turn", timeout=5)
        await task
        assert not result["timed_out"] and result["waited"] >= 0.6 + 0.2  # the reply, then `settle` of quiet
        assert result["entries"][-1]["text"] == "Sure, opening Pages."
        assert [e["kind"] for e in timeline(tmp_path)] == ["agent"]

        demo._said_at = __import__("time").time() + 1  # a line nobody answers
        result = await demo.wait("turn", timeout=5, start_timeout=0.3)
        assert result["timed_out"] and "no reply" in result["note"]
    asyncio.run(run())


def test_wait_for_job_waits_until_no_job_is_running(tmp_path):
    async def run():
        jobs = FakeJobs()
        app = make_app(tmp_path, jobs)

        async def job_finishes():
            await asyncio.sleep(0.6)
            jobs.jobs[0]["state"] = "completed"
        task = asyncio.create_task(job_finishes())
        result = await app.demo.wait("job", timeout=5, start_timeout=0.3)
        await task
        assert not result["timed_out"] and result["waited"] >= 0.6
        assert result["jobs"][0]["state"] == "completed"
    asyncio.run(run())


def test_http_routes_only_exist_in_demo_mode(tmp_path):
    async def run():
        app = make_app(tmp_path)
        app.face.port = 0
        runner = web.AppRunner(app.face.app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        try:
            async with ClientSession() as http:
                async with http.post(f"{base}/demo/say", data=b"nope") as r:
                    assert r.status == 400
                async with http.post(f"{base}/demo/say", data=wav_bytes(b"\0\0" * 10, 24000)) as r:
                    assert r.status == 409  # valid audio, but no voice session yet
                async with http.post(f"{base}/demo/mark", json={"kind": "drop_start", "why": "retake"}) as r:
                    assert (await r.json()) == {"marked": "drop_start"}
                async with http.get(f"{base}/demo/state?after=0") as r:
                    state = await r.json()
                    assert state["next"] == 0 and state["jobs"][0]["job_id"] == "a"
                async with http.get(f"{base}/demo/wait?for=nap") as r:
                    assert r.status == 400
        finally:
            await runner.cleanup()
        assert timeline(tmp_path)[-1] == {**timeline(tmp_path)[-1], "kind": "drop_start", "why": "retake"}

        plain = App("ws://unused", None, jobs=FakeJobs(), agents=["claude"])
        assert plain.demo is None
        assert not [r for r in plain.face.app.router.routes() if str(r.resource.canonical).startswith("/demo")]
    asyncio.run(run())


def test_a_permission_request_stops_the_job_wait_and_the_director_answers_it(tmp_path):
    async def run():
        jobs = FakeJobs()
        app = make_app(tmp_path, jobs)
        assert (await app.demo.answer(True)) == {"error": "no permission request is waiting"}
        app.face.last["bubble"] = {"type": "bubble", "text": "Allow Bash? ls", "ask": {"job_id": "a", "request_id": "r1"}}
        result = await app.demo.wait("job", timeout=5)
        assert not result["timed_out"] and "permission" in result["note"]
        assert result["asking"]["text"] == "Allow Bash? ls"
        assert (await app.demo.answer(True)) == {"answered": "allow", "job_id": "a"}
        assert jobs.answered == ("a", "r1", {"decision": "allow"})
        assert timeline(tmp_path)[-1]["kind"] == "answer"
    asyncio.run(run())
