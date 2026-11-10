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
from collections import deque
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


class Audio:
    """Plays PCM16 chunks in order and streams the microphone to on_mic.

    clear() drops queued speech (barge-in). on_level(0..1) reports the loudness of what is
    actually playing, so the mouth matches the voice.
    """

    def __init__(self, rate: int, on_mic: Callable[[bytes], Awaitable[None]],
                 on_level: Callable[[float], None] = lambda v: None, echo_cancellation: bool = True,
                 block: int = 480):
        self.rate, self.on_mic, self.on_level, self.block = rate, on_mic, on_level, block
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._segments = deque()  # (item_id, content_index, bytes) in speaker order
        self._positions: dict[tuple[str, int], list[int]] = {}  # received, rendered PCM bytes
        self._aec = None
        if echo_cancellation:
            try:
                from .vendor.echo_canceller import EchoCanceller
                self._aec = EchoCanceller(rate, rate)
            except Exception as e:  # missing native library or unsupported rate: keep working without it
                log.warning("echo cancellation unavailable (%s); use headphones", e)

    def play(self, pcm16: bytes, item_id: str = "", content_index: int = 0) -> None:
        if not pcm16:
            return
        with self._lock:
            self._buf.extend(pcm16)
            key = (item_id, content_index)
            self._segments.append((key, len(pcm16)))
            position = self._positions.setdefault(key, [0, 0])
            position[0] += len(pcm16)
            # Finished items need no correction. Keep recent positions in case
            # the next audio chunk belongs to the same item.
            for old in list(self._positions)[:-128]:
                if self._positions[old][0] == self._positions[old][1]:
                    del self._positions[old]

    def clear(self) -> list[dict]:
        """Drop queued audio and snapshot each cut item's rendered position.

        Like the demo's AudioWorklet, count samples handed to the output callback,
        rather than elapsed time since the reply started (which includes stalls).
        """
        with self._lock:
            cuts = [{"item_id": item_id, "content_index": index,
                     "audio_end_ms": played * 1000 // (self.rate * 2)}
                    for (item_id, index), (received, played) in self._positions.items()
                    if item_id and played < received]
            self._buf.clear()
            self._segments.clear()
            self._positions.clear()
        self.on_level(0.0)
        return cuts

    def _take(self, n: int) -> bytes:
        """Consume one speaker block and its item positions under the same lock."""
        with self._lock:
            chunk = bytes(self._buf[:n])
            del self._buf[:n]
            remaining = len(chunk)
            while remaining:
                key, size = self._segments.popleft()
                used = min(remaining, size)
                self._positions[key][1] += used
                remaining -= used
                if used < size:
                    self._segments.appendleft((key, size - used))
            return chunk

    async def run(self) -> None:
        """Open both streams and forward microphone audio until cancelled."""
        import sounddevice as sd

        loop = asyncio.get_running_loop()
        mic: asyncio.Queue[bytes] = asyncio.Queue(maxsize=128)
        offsets = {"in": 0.0, "out": 0.0}

        def speaker(out, frames, time_info, status) -> None:
            n = frames * 2
            chunk = self._take(n)
            out[:len(chunk)] = chunk
            out[len(chunk):] = b"\0" * (n - len(chunk))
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
