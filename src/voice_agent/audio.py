"""Microphone and speaker as PCM16 mono streams, with echo cancellation.

Echo cancellation is speech-to-speech's (WebRTC AEC3, vendored in vendor/), wired the same way
as its `_open_audio_streams`: every speaker block is handed to the canceller with its DAC time and
every microphone block with its ADC time, both mapped to one monotonic clock. With it on, the mic
no longer hears the agent's own voice, so no headphones are needed.
"""

import asyncio
import logging
import threading
import time
from typing import Awaitable, Callable

import numpy as np

log = logging.getLogger(__name__)


def _stream_clock_offset(stream) -> float:
    """Map a PortAudio stream's time base to time.monotonic() (as speech-to-speech does)."""
    estimates = []
    for _ in range(5):
        before = time.monotonic()
        stream_time = stream.time
        after = time.monotonic()
        estimates.append((after - before, (before + after) / 2 - stream_time))
    return min(estimates)[1]  # the shortest read is the least skewed by scheduling


def mix(agent: bytes, user: bytes, n: int) -> bytes:
    """n bytes of PCM16: both voices summed, clipped, and padded with silence."""
    if not user:
        return agent + b"\0" * (n - len(agent))
    total = np.zeros(n // 2, np.int32)
    for pcm in (agent, user):
        samples = np.frombuffer(pcm, dtype=np.int16)
        total[:len(samples)] += samples
    return np.clip(total, -32768, 32767).astype(np.int16).tobytes()


class Audio:
    """Plays PCM16 chunks in order and streams the microphone to on_mic.

    clear() drops queued speech (barge-in). on_level(0..1) reports the loudness of what is
    actually playing, so the mouth matches the voice. play_user() mixes in a second voice, the
    scripted user of a demo, which the mouth ignores.
    """

    def __init__(self, rate: int, on_mic: Callable[[bytes], Awaitable[None]],
                 on_level: Callable[[float], None] = lambda v: None, echo_cancellation: bool = True,
                 block: int = 480):
        self.rate, self.on_mic, self.on_level, self.block = rate, on_mic, on_level, block
        self._buf = bytearray()
        self._user = bytearray()  # a demo's scripted user voice
        self._lock = threading.Lock()
        self._aec = None
        if echo_cancellation:
            try:
                from .vendor.echo_canceller import EchoCanceller
                self._aec = EchoCanceller(rate, rate)
            except Exception as e:  # missing native library or unsupported rate: keep working without it
                log.warning("echo cancellation unavailable (%s); use headphones", e)

    def play(self, pcm16: bytes) -> None:
        with self._lock:
            self._buf.extend(pcm16)

    def play_user(self, pcm16: bytes) -> None:
        with self._lock:
            self._user.extend(pcm16)

    @property
    def busy(self) -> bool:
        """Speech is still queued for the speaker, the agent's or the scripted user's."""
        return bool(self._buf or self._user)

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()
        self.on_level(0.0)

    async def run(self) -> None:
        """Open both streams and forward microphone audio until cancelled."""
        import sounddevice as sd

        loop = asyncio.get_running_loop()
        mic: asyncio.Queue[bytes] = asyncio.Queue(maxsize=128)
        offsets = {"in": 0.0, "out": 0.0}

        def speaker(out, frames, time_info, status) -> None:
            n = frames * 2
            with self._lock:
                chunk = bytes(self._buf[:n])
                del self._buf[:n]
                user = bytes(self._user[:n])
                del self._user[:n]
            out[:] = mix(chunk, user, n)
            if self._aec is not None:
                self._aec.render(bytes(out), time_info.outputBufferDacTime + offsets["out"])
            samples = np.frombuffer(chunk, dtype=np.int16) if chunk else np.zeros(1, np.int16)
            self.on_level(min(1.0, float(np.sqrt(np.mean(samples.astype(np.float32) ** 2))) / 8000))

        def microphone(data, frames, time_info, status) -> None:
            chunk = bytes(data)
            if self._aec is not None:
                chunk = self._aec.capture(chunk, time_info.inputBufferAdcTime + offsets["in"],
                                          lost_input=bool(status and status.input_overflow))
                if not chunk:
                    return  # the canceller works in 10 ms frames and keeps the remainder
            loop.call_soon_threadsafe(lambda: mic.full() or mic.put_nowait(chunk))

        opts = dict(samplerate=self.rate, channels=1, dtype="int16", blocksize=self.block)
        inp = sd.RawInputStream(callback=microphone, **opts)
        out = sd.RawOutputStream(callback=speaker, **opts)
        offsets["in"], offsets["out"] = _stream_clock_offset(inp), _stream_clock_offset(out)  # before start
        try:
            inp.start()
            out.start()
            while True:
                await self.on_mic(await mic.get())
        finally:
            for stream in (inp, out):
                stream.stop()
                stream.close()
