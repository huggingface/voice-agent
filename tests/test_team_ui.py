"""Check the team map's two independent selections in Chromium."""

import os
from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright.sync_api")
FACE = Path(__file__).resolve().parents[1] / "src/voice_agent/face"


def test_inspection_does_not_change_voice_or_draft():
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True, executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE")
        )
        page = browser.new_page()
        page.add_init_script("""
            window.sent = []
            window.WebSocket = class {
              static OPEN = 1
              constructor() { this.readyState = 1; setTimeout(() => this.onopen(), 0) }
              send(payload) { sent.push(JSON.parse(payload)) }
              close() {}
            }
        """)
        members = [
            dict(name=name, role=role, parent=parent, model="Astra 6.3", history=[])
            for name, role, parent in [
                ("Ari", "Lead", None),
                ("Rev", "Reviewer", "Ari"),
                ("Jo", "Dev", "Ari"),
            ]
        ]

        def respond(route):
            path = route.request.url.removeprefix("http://127.0.0.1:8787/")
            if path == "team":
                route.fulfill(
                    json=dict(members=members, models=["Astra 6.3"], speakers=[])
                )
            elif path.startswith("terminal?"):
                rows = (
                    [dict(stream="output", text="<b>review</b>")]
                    if path.endswith("Rev")
                    else []
                )
                route.fulfill(json=rows)
            elif path in {
                "team.html",
                "team.css",
                "team.js",
                "characters.js",
                "fonts/Silkscreen-Regular.ttf",
            }:
                route.fulfill(path=FACE / path)
            else:
                route.abort()

        page.route("http://127.0.0.1:8787/**", respond)
        page.goto("http://127.0.0.1:8787/team.html")
        page.click(".talk")
        page.fill("input", "still talking to Ari")
        page.click(".card:has-text('Rev')")
        page.wait_for_selector("#output .output")
        assert page.inner_text("#output") == "<b>review</b>"
        page.click(".card:has-text('Jo')")
        page.wait_for_selector("#output:text('No coding activity yet.')")
        page.click("#dismiss")
        assert page.inner_text("h2") == "Ari"
        assert page.input_value("input") == "still talking to Ari"
        assert not page.evaluate("sent.some(msg => msg.select)")
        page.click("#retry")
        page.click(".card:has-text('Rev')")
        page.click("#handoff")
        assert page.evaluate(
            "sent.filter(msg => msg.select).map(msg => msg.select)"
        ) == ["Ari", "Rev"]
        assert page.inner_text("h2") == "Rev"
        browser.close()


def test_local_page_with_relative_assets(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import Mock

    from voice_agent import team_voice
    from voice_agent.team import MODELS, Team

    folder = tmp_path / "round #1"
    folder.mkdir()
    (folder / "index.html").write_text('<main></main><script src="board.js"></script>')
    (folder / "board.js").write_text(
        'document.querySelector("main").textContent = "Game 1 of 6"'
    )
    link = team_voice.VoiceLink(Team(tmp_path), "ws://local", MODELS, [])
    link.audio = Mock()
    link.select("Ari")
    session = link.connect(None)
    launch = Mock(return_value=True)
    monkeypatch.setattr(team_voice.webbrowser, "open_new_tab", launch)
    asyncio.run(session.tools.call("show_page", {"path": "round #1/index.html"}))
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True, executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE")
        )
        page = browser.new_page()
        page.goto(launch.call_args.args[0])
        assert page.locator("main").inner_text() == "Game 1 of 6"
        browser.close()
