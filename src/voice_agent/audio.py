"""Microphone and speaker as PCM16 mono streams (sounddevice / PortAudio)."""

import asyncio
import threading
from typing import Awaitable, Callable

import numpy as np


class Speaker:
    """Plays PCM16 chunks in order. clear() drops what is queued (barge-in).

    on_level(0..1) reports the loudness of what is actually playing, so the mouth matches the voice.
    """

    def __init__(self, rate: int, on_level: Callable[[float], None] = lambda v: None, block: int = 480):
        import sounddevice as sd

        self.on_level = on_level
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._stream = sd.RawOutputStream(samplerate=rate, channels=1, dtype="int16", blocksize=block, callback=self._fill)
        self._stream.start()

    def play(self, pcm16: bytes) -> None:
        with self._lock:
            self._buf.extend(pcm16)

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()
        self.on_level(0.0)

    def _fill(self, out, frames, _time, _status) -> None:
        n = frames * 2
        with self._lock:
            chunk = bytes(self._buf[:n])
            del self._buf[:n]
        out[:len(chunk)] = chunk
        out[len(chunk):] = b"\0" * (n - len(chunk))
        samples = np.frombuffer(chunk, dtype=np.int16) if chunk else np.zeros(1, np.int16)
        self.on_level(min(1.0, float(np.sqrt(np.mean(samples.astype(np.float32) ** 2))) / 8000))


async def stream_mic(rate: int, on_chunk: Callable[[bytes], Awaitable[None]], block: int = 1600) -> None:
    """Send microphone audio to on_chunk forever (100 ms blocks at 16 kHz)."""
    import sounddevice as sd

    loop = asyncio.get_running_loop()
    q: asyncio.Queue[bytes] = asyncio.Queue()
    with sd.RawInputStream(samplerate=rate, channels=1, dtype="int16", blocksize=block,
                           callback=lambda data, *_: loop.call_soon_threadsafe(q.put_nowait, bytes(data))):
        while True:
            await on_chunk(await q.get())
