"""Real bubble/history DOM checks. Run with `uv run --with playwright pytest`.

Install a Chromium browser with `playwright install chromium` first, or set
PLAYWRIGHT_CHROMIUM_EXECUTABLE to an existing browser binary.
"""

import os
from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright.sync_api")
FACE = Path(__file__).resolve().parents[1] / "src/voice_agent/face"


@pytest.fixture
def page():
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(headless=True, executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE"))
        page = browser.new_page(viewport={"width": 440, "height": 650})
        page.add_init_script("""window.WebSocket = class {
          constructor() { this.readyState = 1 } send() {}
        };
        window.fetch = async () => ({json: async () => ({entries: [], next: 0})});
        """)
        yield page
        browser.close()


def send(page, *messages):
    page.evaluate("messages => messages.forEach(onMessage)", list(messages))


def say(page, response, text):
    send(page, {"type": "voice", "state": "speaking"},
         {"type": "said", "response_id": response, "text": text})


def correct(page, response, text):
    send(page, {"type": "assistant_heard", "response_id": response, "text": text})


def test_bubble_pen_and_response_isolation(page):
    page.goto((FACE / "index.html").as_uri())
    say(page, "r1", "Great 🐶 dogs are the best.")
    correct(page, "r1", "Great   🐶")
    body = page.locator(".bub.agent .body")
    struck = body.locator("s.unheard")
    assert struck.text_content() == "dogs are the best."
    assert body.text_content() == "Great 🐶 dogs are the best."
    assert struck.evaluate("e => getComputedStyle(e).animationName") == "unheard-strike"
    assert struck.evaluate("e => getComputedStyle(e).animationDuration") == "0.45s"
    # A later, more precise correction is measured against the full reply.
    correct(page, "r1", "Great 🐶 dogs")
    assert struck.text_content() == "are the best."
    if os.getenv("VOICE_UI_SCREENSHOT"):
        page.wait_for_timeout(1700)
        page.screenshot(path=os.environ["VOICE_UI_SCREENSHOT"], omit_background=True)
    say(page, "r2", "A fresh reply.")
    correct(page, "r1", "")
    assert body.text_content() == "A fresh reply." and struck.count() == 0
    # Tool/permission bubbles must also survive an old speech correction.
    send(page, {"type": "bubble", "text": "Allow access?", "ask": {"job_id": "j", "request_id": "q"}})
    correct(page, "r2", "")
    assert body.text_content() == "Allow access?"
    assert page.locator(".pbtn").all_text_contents() == ["ALLOW", "DENY"]
    page.locator(".bub.agent").evaluate("e => e.remove()")
    # Simulate the normal auto-dismiss bookkeeping as well as removing the node.
    page.evaluate("agentBub = null")
    correct(page, "r2", "")
    assert page.locator(".bub.agent").count() == 0


def test_empty_and_mismatched_corrections_and_reduced_motion(page):
    page.emulate_media(reduced_motion="reduce")
    page.goto((FACE / "index.html").as_uri())
    say(page, "r1", "Nothing was heard.")
    correct(page, "r1", "")
    struck = page.locator("s.unheard")
    assert struck.text_content() == "Nothing was heard."
    assert struck.evaluate("e => getComputedStyle(e).animationName") == "none"
    assert struck.evaluate("e => getComputedStyle(e).backgroundSize") == "0px 0px, 100% 1.5px"
    correct(page, "r1", "<img src=x onerror=alert(1)>")
    assert page.locator(".bub.agent .body").text_content() == "<img src=x onerror=alert(1)>"
    assert page.locator(".bub.agent img").count() == 0


def test_history_replays_old_corrections_without_animation(page):
    page.goto((FACE / "history.html").as_uri())
    entries = [{"id": 0, "t": 1, "who": "agent", "text": "Hello there. More words."},
               {"id": 1, "t": 2, "who": "you", "text": "Wait!"}]
    page.evaluate("entries => entries.forEach(add)", entries)
    entries[0]["heard_text"] = "Hello there."
    page.evaluate("entry => add(entry)", entries[0])
    assert page.locator(".bub").count() == 2
    assert page.locator("s.unheard").text_content() == "More words."
    assert page.locator("s.unheard").evaluate("e => getComputedStyle(e).animationName") == "none"
    page.evaluate("""Object.defineProperty(navigator, 'clipboard', {value: {
      writeText: async text => { window.copied = text }
    }});""")
    page.locator("#copy").click()
    copied = page.evaluate("window.copied")
    assert "Hello there." in copied and "More words." not in copied and "Wait!" in copied


@pytest.mark.parametrize("auth_first", [False, True])
def test_auth_status_preserves_permission_text_and_button_target(page, auth_first):
    page.set_viewport_size({"width": 340, "height": 440})  # the native window's default size
    page.goto((FACE / "index.html").as_uri())
    page.evaluate("window.sent = []; send = msg => window.sent.push(msg)")
    permission = {"type": "bubble", "text": "Allow editing /site/index.html?", "links": [],
                  "ask": {"job_id": "j", "request_id": "q"}}
    auth = {"type": "auth_status", "text": "HF-voice rejected your credentials (HTTP 401). Run `uvx hf auth login` "
            "and check that your token/account can access the endpoint. HF_TOKEN overrides the saved login; "
            "update or unset it and restart if it is set. Voice paused. Click to retry after fixing access."}
    # Also covers a question arriving after an auth failure, including replay order.
    send(page, *([auth, permission] if auth_first else [permission, auth]), {"type": "paused"})
    assert page.locator(".bub.agent .body").text_content() == permission["text"]
    assert page.locator(".auth-status").text_content() == auth["text"]
    assert page.locator(".btns").all_text_contents() == ["ALLOWDENY"]
    assert page.locator(".auth-status button").count() == 0
    assert page.locator(".bub.agent .body").bounding_box()["y"] >= 0
    status = page.locator(".auth-status")
    assert status.evaluate("e => e.scrollHeight > e.clientHeight")
    status.evaluate("e => e.scrollTop = e.scrollHeight")
    assert status.evaluate("e => e.scrollTop > 0")
    page.get_by_role("button", name="ALLOW", exact=True).click()
    assert page.evaluate("window.sent.at(-1)") == {"type": "answer", "job_id": "j", "request_id": "q", "allow": True}
    assert page.locator(".auth-status").is_visible()
    send(page, {"type": "auth_status", "text": ""})
    assert page.locator(".auth-status").is_hidden()
