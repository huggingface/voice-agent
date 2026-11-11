"""The room UI in Chromium, on the real backend, against a local fake voice service. No model calls.

Run with `uv run --with playwright pytest`. Install a Chromium browser with
`playwright install chromium` first, or set PLAYWRIGHT_CHROMIUM_EXECUTABLE.
"""

import asyncio
import base64
import json
import os
import re
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from voice_agent.interrogation import CASE, create_app

playwright = pytest.importorskip("playwright.async_api")
ROOM = Path(__file__).resolve().parents[1] / "spaces/interrogation/room"
BADGE_REPLY = "Someone borrowed my badge. It happens."
LONG_REPLY = "Look, I was home by nine and I can prove it if you give me a minute."


def test_room_files_it_references_exist():
    html = (ROOM / "index.html").read_text()
    js = (ROOM / "room.js").read_text()
    for path in re.findall(r'(?:src|href)="static/([^"]+)"', html):
        assert (ROOM / path).is_file(), path
    frames = set(re.findall(r"'(idle|talk-\d)'", js))
    assert frames == {"idle", "talk-1", "talk-2"}
    for frame in frames:
        assert (ROOM / f"art/ren-calder-{frame}.png").is_file()
    # The static root is public: keep it to page assets only.
    assert {p.suffix for p in ROOM.rglob("*") if p.is_file()} <= {".html", ".css", ".js", ".png"}


def test_room_plays_a_case_against_the_real_backend():
    async def run():
        upstream = []

        async def fake_voice(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            n = 0
            async for message in ws:
                data = json.loads(message.data)
                upstream.append(data)
                if data["type"] == "conversation.item.create" and data["item"].get("role") == "user":
                    n += 1
                    text = data["item"]["content"][0]["text"]
                    rid, iid = f"r{n}", f"i{n}"
                    words = LONG_REPLY if "interrupt" in text else BADGE_REPLY
                    tool = "admit" if "why" in text else "sweat"
                    await ws.send_json({"type": "response.created", "response": {"id": rid}})
                    await ws.send_json({"type": "response.output_audio_transcript.delta", "response_id": rid,
                                        "item_id": iid, "delta": words})
                    for _ in range(6):  # 3 s of quiet PCM16 in 0.5 s chunks
                        await ws.send_json({"type": "response.output_audio.delta", "response_id": rid, "item_id": iid,
                                            "content_index": 0, "delta": base64.b64encode(b"\0\0" * 12000).decode()})
                    if "interrupt" in text:
                        await asyncio.sleep(0.6)
                        await ws.send_json({"type": "input_audio_buffer.speech_started"})
                        await ws.send_json({"type": "response.done", "response": {"id": rid}})
                        await ws.send_json({"type": "input_audio_buffer.speech_stopped"})
                        continue
                    await ws.send_json({"type": "response.function_call_arguments.done", "call_id": f"c{n}",
                                        "name": tool, "arguments": "{}"})
                    await ws.send_json({"type": "response.done", "response": {"id": rid}})
                elif data["type"] == "conversation.item.retrieve" and data["item_id"] == "i2":
                    await ws.send_json({"type": "conversation.item.retrieved", "item": {
                        "id": data["item_id"], "role": "assistant", "status": "incomplete",
                        "content": [{"transcript": "Look, I was home by nine"}]}})
                elif data["type"] == "response.create":
                    await ws.send_json({"type": "response.done"})
            return ws

        def sent(kind):
            return [m for m in upstream if m["type"] == kind]

        remote_app = web.Application()
        remote_app.router.add_get("/realtime", fake_voice)
        async with TestServer(remote_app) as remote:
            url = str(remote.make_url("/realtime")).replace("http://", "ws://")
            async with TestServer(create_app(ROOM, url=url, token="test-secret")) as server, \
                    playwright.async_playwright() as p:
                browser = await p.chromium.launch(
                    executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE"),
                    args=["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
                          "--autoplay-policy=no-user-gesture-required"])
                page = await browser.new_page(viewport={"width": 1280, "height": 720})
                failed, errors = [], []
                page.on("response", lambda r: r.status >= 400 and failed.append(r.url))
                page.on("pageerror", lambda e: errors.append(e))
                await page.route(re.compile(r"^https://fonts\."), lambda route: route.abort())
                await page.goto(str(server.make_url("/")))
                await page.wait_for_function("document.querySelectorAll('.slip').length === 3")

                # Nothing connects or listens until the player enters.
                await page.wait_for_timeout(300)
                assert not upstream
                assert await page.inner_text("#cardTitle") == CASE["title"].upper()
                await page.click("#enter")
                await page.wait_for_selector(".scene.live")
                await page.wait_for_function("document.getElementById('timer').textContent < '15:00'")

                # The case file comes from /api/case; showing a slip puts it in front of the suspect.
                await page.click("#folder")
                assert await page.is_visible("#file")
                slips = page.locator(".slip")
                for n, evidence in enumerate(CASE["evidence"]):
                    assert evidence["text"] in await slips.nth(n).inner_text()
                await slips.nth(0).locator(".btn").click()
                assert not await page.is_visible("#file")
                await page.wait_for_function(f"document.getElementById('said').textContent === {json.dumps(BADGE_REPLY)}")
                questions = [m["item"]["content"][0]["text"] for m in sent("conversation.item.create")
                             if m["item"].get("role") == "user"]
                assert CASE["evidence"][0]["text"] in questions[0]
                assert await slips.nth(0).get_attribute("class") == "slip print shown"
                await page.wait_for_function("document.querySelectorAll('#meter i.on').length === 1")
                assert await page.locator("#drops rect").count() == 2
                assert sent("input_audio_buffer.append"), "the microphone streams after entering"

                # The mouth moves while his audio plays and rests afterwards.
                frames = await page.evaluate("""async () => {
                  const seen = new Set();
                  for (let i = 0; i < 20; i++) { seen.add(document.getElementById('sprite').src.split('-').pop()); await new Promise(r => setTimeout(r, 70)); }
                  return [...seen];
                }""")
                assert {"idle.png", "1.png", "2.png"} <= set(frames)
                await page.wait_for_function("document.getElementById('sprite').src.endsWith('-idle.png')", timeout=8000)

                # Talking over him: the browser reports what it actually played, and the unheard rest is crossed out.
                await page.fill("#q", "Let me interrupt you there.")
                await page.press("#q", "Enter")
                await page.wait_for_function("document.querySelector('#said s') !== null", timeout=8000)
                cut = sent("conversation.item.truncate")[-1]
                assert cut["item_id"] == "i2" and 0 < cut["audio_end_ms"] < 3000
                assert await page.inner_text("#said s") == LONG_REPLY[len("Look, I was home by nine"):]
                assert await page.evaluate("document.getElementById('sprite').src.endsWith('-idle.png')")

                # The confession wins without ending the conversation.
                await page.fill("#q", "Then tell me why you did it.")
                await page.press("#q", "Enter")
                await page.wait_for_selector(".scene.won")
                assert (await page.inner_text("#timer")).startswith("CASE CLOSED - ")
                assert await page.locator("#meter i.on").count() == 3
                await page.click("#folder")
                assert await page.is_visible(".stamp")
                await page.keyboard.press("Escape")
                await page.click("#logbtn")
                log = await page.inner_text("#log")
                assert "Then tell me why you did it." in log and BADGE_REPLY in log
                assert await page.is_visible(".scene.live #ask")

                assert not failed and not errors, (failed, errors)
                if os.getenv("ROOM_SCREENSHOT"):
                    await page.screenshot(path=os.environ["ROOM_SCREENSHOT"])
                await browser.close()

    asyncio.run(run())
