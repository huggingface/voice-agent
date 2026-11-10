"""Playback cuts are measured in rendered samples; corrections target their own reply."""

import asyncio
import base64

from voice_agent.audio import Audio
from voice_agent.app import App
from voice_agent.realtime import RealtimeSession
from voice_agent.tools import Tools


def test_speaker_cut_tracks_items_and_silence():
    audio = Audio(24000, lambda b: None, echo_cancellation=False)
    audio.play(b"a" * 4800, "first")  # 100 ms
    audio.play(b"b" * 9600, "second", 1)  # 200 ms
    assert audio._take(7200) == b"a" * 4800 + b"b" * 2400
    assert audio.clear() == [{"item_id": "second", "content_index": 1, "audio_end_ms": 50}]
    assert audio._take(480) == b""  # silence does not advance any item's clock
    assert audio.clear() == []  # repeated interruptions never send the same cut twice
    audio.play(b"c" * 4800, "third")
    assert audio.clear() == [{"item_id": "third", "content_index": 0, "audio_end_ms": 0}]
    audio.play(b"d" * 4800, "fourth")
    assert audio._take(9600) == b"d" * 4800
    assert audio.clear() == []


def test_barge_in_corrects_completed_playback_and_ignores_late_chunks():
    async def run():
        audio = Audio(24000, lambda b: None, echo_cancellation=False)
        events, sent = [], []

        def event(kind, data):
            events.append((kind, data))
            if kind == "barge_in":
                return audio.clear()

        session = RealtimeSession("ws://unused", None, Tools(), "", audio.play, event)
        session.send = lambda ev: sent.append(ev) or asyncio.sleep(0)
        await session.handle({"type": "response.created", "response": {"id": "r1"}})
        await session.handle({"type": "response.output_item.added", "response_id": "r1",
                              "item": {"id": "i1", "role": "assistant"}})
        await session.handle({"type": "response.audio_transcript.delta", "response_id": "r1", "item_id": "i1",
                              "delta": "Hello there, here is the answer."})
        await session.handle({"type": "response.audio.delta", "response_id": "r1", "item_id": "i1",
                              "delta": base64.b64encode(b"a" * 48000).decode()})
        audio._take(12000)  # the server finished generating, but only 250 ms played
        await session.handle({"type": "response.done", "response": {"id": "r1", "status": "completed"}})
        await session.handle({"type": "input_audio_buffer.speech_started"})
        assert sent == [
            {"type": "conversation.item.truncate", "item_id": "i1", "content_index": 0, "audio_end_ms": 250},
            {"type": "conversation.item.retrieve", "item_id": "i1", "event_id": "heard_text_i1"},
        ]
        before = len(events)
        for ev in ({"type": "response.output_audio.delta", "delta": base64.b64encode(b"b" * 4800).decode()},
                   {"type": "response.output_audio_transcript.delta", "delta": "late words"}):
            await session.handle({**ev, "response_id": "r1", "item_id": "i1"})
        assert len(events) == before and audio._take(4800) == b""
        # A newer response is already visible when the old correction arrives.
        await session.handle({"type": "response.created", "response": {"id": "r2"}})
        await session.handle({"type": "response.output_audio_transcript.delta", "response_id": "r2",
                              "item_id": "i2", "delta": "New answer."})
        await session.handle({"type": "conversation.item.retrieved", "item": {
            "id": "i1", "role": "assistant", "status": "incomplete",
            "content": [{"type": "audio", "transcript": "Hello there,"}]}})
        assert events[-1] == ("assistant_heard", {"response_id": "r1", "text": "Hello there,"})
        await session.handle({"type": "error", "error": {
            "type": "conversation_item_not_found", "event_id": "heard_text_i1"}})
        assert events[-1] == ("assistant_heard", {"response_id": "r1", "text": ""})
        before = len(events)
        await session.handle({"type": "conversation.item.retrieved", "item": {
            "id": "i2", "role": "assistant", "status": "completed", "content": [{"transcript": "New answer."}]}})
        assert len(events) == before  # completed, uncut items don't animate

    asyncio.run(run())


def test_multi_item_reply_and_late_history_correction():
    async def run():
        app = App("ws://unused", None, jobs=None, agents=[])
        app.face.send = lambda **msg: asyncio.sleep(0)
        session = app.session
        for response, item, text in [("r1", "i1", "Hello there."), ("r1", "i2", "More words."),
                                     ("r2", "i3", "Next reply.")]:
            if response != session._response_id:
                await session.handle({"type": "response.created", "response": {"id": response}})
            await session.handle({"type": "response.audio_transcript.delta", "response_id": response,
                                  "item_id": item, "delta": text})
        app._on_voice_event("heard", "Wait!")
        cursor = len(app.history)
        session._heard_text("i1", "Hello")
        session._heard_text("i2", "")
        entries = (await app._conversation(cursor))["entries"]
        assert entries[0]["heard_text"] == "Hello"
        assert entries[0]["text"] == "Hello there. More words."
        assert app.history[1]["text"] == "Next reply."
        await asyncio.sleep(0)

    asyncio.run(run())
