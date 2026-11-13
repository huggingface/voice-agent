"""Time read-only review lookups, optionally including a fresh voice session.

Run: uv run --frozen python scripts/benchmark_review.py --voice --output /tmp/review-timing.json
No microphone, speaker, browser, chat messages or coding jobs are started.
"""

import argparse
import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import time
from unittest.mock import Mock, patch

from voice_agent import work_context
from voice_agent.app import App, HOSTED_HF_VOICE, hf_token


class Trace:
    def __init__(self):
        self.started = time.perf_counter()
        self.events = []

    def record(self, stage, started, **extra):
        self.events.append({"stage": stage, "at_s": round(started - self.started, 4),
                            "duration_s": round(time.perf_counter() - started, 4), **extra})

    @asynccontextmanager
    async def instrument(self):
        source, call = work_context.saved_chats, work_context.SavedChats.call
        live, github = work_context.live_chat, work_context.read_pull_request

        @asynccontextmanager
        async def timed_source():
            began = time.perf_counter()
            async with source() as reader:
                self.record("history_connect", began)
                yield reader
                began = time.perf_counter()
            self.record("history_close", began)

        async def timed_call(reader, method, params):
            began = time.perf_counter()
            try:
                return await call(reader, method, params)
            finally:
                self.record("history_call", began, method=method)

        async def timed_live(*args, **kwargs):
            began = time.perf_counter()
            try:
                return await live(*args, **kwargs)
            finally:
                self.record("live_status", began)

        async def timed_github(*args, **kwargs):
            began = time.perf_counter()
            try:
                return await github(*args, **kwargs)
            finally:
                self.record("github", began)

        with patch.object(work_context, "saved_chats", timed_source), \
             patch.object(work_context.SavedChats, "call", timed_call), \
             patch.object(work_context, "live_chat", timed_live), \
             patch.object(work_context, "read_pull_request", timed_github):
            yield


async def benchmark_tools(project, repeats):
    trace = Trace()
    runs = []
    work = work_context.WorkContext()
    async with trace.instrument():
        for _ in range(repeats):
            began = time.perf_counter()
            result = await work.briefing(period="recent", project=project)
            runs.append({"duration_s": round(time.perf_counter() - began, 3),
                         "payload_bytes": len(json.dumps(result).encode()),
                         "chats_read": result["chats_read"], "items": len(result["items"]),
                         "prs_verified": sum(pr["verified"] for pr in result["pull_requests"]),
                         "errors": len(result["errors"])})
    return {"runs": runs, "stages": trace.events}


async def benchmark_voice(project, prompt=None):
    trace = Trace()
    app = App(HOSTED_HF_VOICE, hf_token(), agents=["codex"], jobs=Mock(), codex_app=True)
    metrics, calls, blocked = {}, [], []
    originals = app.tools.call
    request_start = None
    returned = 0
    response_index = 0
    last_tool_response = 0
    transcript_chars = 0

    def audio(pcm, item_id="", content_index=0):
        if pcm and request_start is not None:
            metrics.setdefault("first_audio_s", round(time.perf_counter() - request_start, 3))
            if returned and response_index > last_tool_response and not app.session._pending_tool_calls:
                metrics.setdefault("answer_audio_s", round(time.perf_counter() - request_start, 3))

    def event(kind, data):
        nonlocal transcript_chars
        if kind == "said" and data:
            transcript_chars += len(data)

    async def tool(name, arguments):
        nonlocal returned, last_tool_response
        began = time.perf_counter()
        if name not in {"get_work_briefing", "list_codex_chats", "read_codex_chat", "inspect_pull_request", "display"}:
            blocked.append(name)
            return {"error": "Only read-only lookups are enabled in this timing test"}
        result = await originals(name, arguments)
        returned += 1
        last_tool_response = response_index
        calls.append({"name": name, "at_s": round(began - request_start, 3),
                      "duration_s": round(time.perf_counter() - began, 3),
                      "payload_bytes": len(json.dumps(result).encode())})
        return result

    app.session.on_audio, app.session.on_event, app.tools.call = audio, event, tool
    original_handle = app.session.handle

    async def handle(message):
        nonlocal response_index
        if message.get("type") == "response.created":
            response_index += 1
        await original_handle(message)

    app.session.handle = handle
    connected = time.perf_counter()
    async with trace.instrument():
        task = asyncio.create_task(app.session.run())
        try:
            async with asyncio.timeout(90):
                while app.session.ws is None:
                    if task.done():
                        await task
                    await asyncio.sleep(0.05)
                metrics["voice_connect_s"] = round(time.perf_counter() - connected, 3)
                request_start = time.perf_counter()
                prompt = prompt or f"Review my recent Codex work{(' on ' + project) if project else ''}. What needs my attention?"
                await app.session.notify(prompt, from_user=True)
                while not (returned and transcript_chars and not app.session.responding and not app.session._tasks
                           and not app.session.tool_outputs_waiting):
                    if task.done():
                        await task
                    await asyncio.sleep(0.1)
                metrics["response_complete_s"] = round(time.perf_counter() - request_start, 3)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    return {**metrics, "transcript_chars": transcript_chars, "tools": calls, "blocked_actions": blocked,
            "stages": trace.events}


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default="speech-to-speech")
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--voice", action="store_true")
    parser.add_argument("--prompt", help="Optional read-only voice question to time")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    # Time the first voice prompt before the tool-only runs can warm anything.
    report = {}
    if args.voice:
        report["voice"] = await benchmark_voice(args.project, args.prompt)
        print("Voice:", json.dumps({k: v for k, v in report["voice"].items() if k != "stages"}), flush=True)
    report["tools"] = await benchmark_tools(args.project, args.repeat)
    print("Lookup runs:", json.dumps(report["tools"]["runs"]), flush=True)
    if args.output:
        args.output.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
