"""Smoke checks for the staged Space, without hosted voice or desktop dependencies."""

import json
import os
import runpy
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
prepare = runpy.run_path(str(ROOT / "spaces/interrogation/prepare.py"))["prepare"]


def test_staged_space_runs_the_real_entrypoint_and_keeps_source_out_of_static(tmp_path):
    room = tmp_path / "approved-room"
    room.mkdir()
    (room / "index.html").write_text('<h1>Room smoke fixture</h1><script src="/static/game.js"></script>')
    (room / "game.js").write_text('console.log("room smoke fixture")')
    staged = prepare(room, tmp_path / "space")
    assert {p.name for p in (staged / "voice_agent").iterdir()} == {
        "__init__.py", "interrogation.py", "realtime.py", "tools.py"
    }
    assert "sdk: docker" in (staged / "README.md").read_text()
    assert not (staged / "pyproject.toml").exists()
    with socket.socket() as port_socket:
        port_socket.bind(("127.0.0.1", 0))
        port = port_socket.getsockname()[1]
    env = {**os.environ, "PYTHONPATH": str(staged), "PORT": str(port)}
    env.pop("HF_TOKEN", None)
    env.pop("HF_VOICE_URL", None)
    process = subprocess.Popen(
        [sys.executable, "-m", "voice_agent.interrogation", "--static", str(staged / "room")],
        cwd=staged, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    try:
        base = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 10
        while True:
            try:
                with urllib.request.urlopen(base + "/api/case", timeout=.5) as response:
                    case = json.load(response)
                break
            except (OSError, urllib.error.URLError):
                assert process.poll() is None, process.stderr.read()
                assert time.monotonic() < deadline, "Staged server did not start"
                time.sleep(.05)
        assert case["suspect"]["name"] == "Ren Calder"
        assert "parts cabinet" not in json.dumps(case)
        for path in ("/", "/static/game.js"):
            with urllib.request.urlopen(base + path, timeout=1) as response:
                assert b"room smoke fixture" in response.read().lower()
        for path in ("/static/interrogation.py", "/voice_agent/interrogation.py",
                     "/static/%2e%2e/voice_agent/interrogation.py"):
            with pytest.raises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(base + path, timeout=1)
            assert error.value.code in (403, 404)
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        process.stderr.close()


def test_staging_requires_a_dedicated_new_destination_and_real_assets(tmp_path):
    room = tmp_path / "room"
    room.mkdir()
    with pytest.raises(ValueError, match="index.html"):
        prepare(room, tmp_path / "space")
    (room / "index.html").write_text("room")
    with pytest.raises(ValueError, match="outside"):
        prepare(room, room / "build")
    destination = tmp_path / "existing"
    destination.mkdir()
    (destination / "keep.txt").write_text("keep")
    with pytest.raises(FileExistsError):
        prepare(room, destination)
    assert (destination / "keep.txt").read_text() == "keep"
    (room / "leaked-file").symlink_to(destination / "keep.txt")
    with pytest.raises(ValueError, match="symbolic"):
        prepare(room, tmp_path / "space")


@pytest.mark.parametrize("private_path", [
    ".env", ".env.production", "private_case.py", "private_case.json",
    "nested/.tokens/secret", "settings.yaml", "credentials.pem", "Dockerfile",
])
def test_staging_rejects_private_and_source_files_before_creating_output(tmp_path, private_path):
    room = tmp_path / "room"
    room.mkdir()
    (room / "index.html").write_text("public room")
    private = room / private_path
    private.parent.mkdir(parents=True, exist_ok=True)
    private.write_text("PRIVATE_DATA_MUST_NOT_BECOME_STATIC")
    destination = tmp_path / "space"
    with pytest.raises(ValueError, match="Only public browser assets"):
        prepare(room, destination)
    assert not destination.exists()
