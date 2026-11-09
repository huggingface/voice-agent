"""Render a demo's user lines with OmniVoice (the k2-fsa/omnivoice Space), as the Agent Manager video did.

    python3 scripts/demo/tts.py demos/pages.md                 # every "say:" line -> demos/pages/voice/
    python3 scripts/demo/tts.py demos/pages.md --text "Can you make it shorter?"   # one new line, same voice
    python3 scripts/demo/tts.py demos/pages.md --voice brit-woman-low              # another designed voice
    python3 scripts/demo/tts.py demos/pages.md --ref me.wav --ref-text "what me.wav says"   # clone a voice

Each line becomes voice/<slug>-<hash>.wav and is listed in voice/manifest.json ({text: file}); lines
already rendered are reused. The voice is designed once from a sample sentence and cached in
demos/voices/, so every line, including ones made mid-run, sounds like the same person.
Needs $HF_TOKEN (or `hf auth login`). Standard library only.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.request
import uuid
from pathlib import Path

SPACE = "https://k2-fsa-omnivoice.hf.space"
SAMPLE = "Agents from any harness. Dozens at a time. Organizing themselves, on a Space that keeps running."
VOICES = {  # OmniVoice design parameters: gender, age, pitch, whisper, accent (from the release video's vo_lab.py)
    "us-man-deep": ("Male / 男", "Middle-aged / 中年", "Very Low Pitch / 极低音调", "Auto", "American Accent / 美式口音"),
    "us-woman-young": ("Female / 女", "Young Adult / 青年", "Moderate Pitch / 中音调", "Auto", "American Accent / 美式口音"),
    "brit-woman-low": ("Female / 女", "Middle-aged / 中年", "Low Pitch / 低音调", "Auto", "British Accent / 英国口音"),
    "brit-man-young": ("Male / 男", "Young Adult / 青年", "Low Pitch / 低音调", "Auto", "British Accent / 英国口音"),
}
SAY = re.compile(r"^\s*(?:(?:[-*]|\d+\.)\s*)?say:\s*(.+?)\s*$", re.MULTILINE)


def token() -> str:
    if os.environ.get("HF_TOKEN"):
        return os.environ["HF_TOKEN"]
    path = Path(os.environ.get("HF_HOME", Path.home() / ".cache/huggingface")) / "token"
    if path.exists():
        return path.read_text().strip()
    sys.exit("Set HF_TOKEN or run `hf auth login`")


def call(fn: str, data: list) -> list:
    """A Gradio endpoint over plain HTTP: queue the call, then read its event stream until it completes."""
    auth = {"Authorization": "Bearer " + token()}
    req = urllib.request.Request(f"{SPACE}/gradio_api/call/{fn}", data=json.dumps({"data": data}).encode(),
                                 headers={**auth, "Content-Type": "application/json"})
    event_id = json.loads(urllib.request.urlopen(req, timeout=60).read())["event_id"]
    event = None
    with urllib.request.urlopen(urllib.request.Request(f"{SPACE}/gradio_api/call/{fn}/{event_id}", headers=auth),
                                timeout=600) as r:
        for raw in r:
            line = raw.decode().strip()
            if line.startswith("event:"):
                event = line.split(":", 1)[1].strip()
            elif line.startswith("data:") and event == "complete":
                return json.loads(line[5:].strip())
            elif line.startswith("data:") and event == "error":
                raise RuntimeError(f"OmniVoice {fn} failed: {line[5:].strip()[:300]}")
    raise RuntimeError(f"OmniVoice {fn} ended without a result")


def upload(path: Path) -> dict:
    boundary = uuid.uuid4().hex
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="{path.name}"\r\n'
            "Content-Type: audio/wav\r\n\r\n").encode() + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(f"{SPACE}/gradio_api/upload", data=body, headers={
        "Content-Type": f"multipart/form-data; boundary={boundary}", "Authorization": "Bearer " + token()})
    return {"path": json.loads(urllib.request.urlopen(req, timeout=120).read())[0], "meta": {"_type": "gradio.FileData"}}


def fetch(result: list, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(result[0]["url"], headers={"Authorization": "Bearer " + token()})
    path.write_bytes(urllib.request.urlopen(req, timeout=120).read())


def reference(voices: Path, name: str) -> Path:
    """The designed voice's sample, made once and kept, so every later line is cloned from the same one."""
    path = voices / f"{name}.wav"
    if not path.exists():
        print(f"designing voice {name}", flush=True)
        fetch(call("_design_fn", [SAMPLE, "English", 32, 2.0, True, 1.0, None, True, True, *VOICES[name], "Auto"]), path)
    return path


def duration(text: str) -> float:
    """A comfortable spoken length: about 2.6 words a second."""
    return round(max(1.2, len(text.split()) / 2.6), 2)


def file_for(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "line"
    return f"{slug}-{hashlib.sha1(text.encode()).hexdigest()[:8]}.wav"


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("script", type=Path, help="the demo script; its say: lines are rendered")
    p.add_argument("--text", action="append", help="render this line instead of the script's (repeatable)")
    p.add_argument("--voice", default="us-man-deep", choices=sorted(VOICES), help="a designed voice")
    p.add_argument("--ref", type=Path, help="clone this voice instead (a WAV of a few seconds of speech)")
    p.add_argument("--ref-text", default="", help="what --ref says")
    a = p.parse_args()
    if a.ref and not a.ref_text:
        p.error("--ref needs --ref-text")
    out = a.script.with_suffix("") / "voice"
    manifest_path = out / "manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    lines = a.text or SAY.findall(a.script.read_text())
    if not lines:
        sys.exit(f"no say: lines in {a.script}")
    ref, ref_text = (a.ref, a.ref_text) if a.ref else (reference(a.script.parent / "voices", a.voice), SAMPLE)
    voice = None
    for text in lines:
        name = manifest.get(text) or file_for(text)
        if not (out / name).exists():
            voice = voice or upload(ref)
            print(f"rendering {name}", flush=True)
            fetch(call("_clone_fn", [text, "English", voice, ref_text, None, 32, 2.0, True, 1.0, duration(text),
                                     True, True]), out / name)
        manifest[text] = name
        print(out / name)
    manifest_path.write_text(json.dumps(manifest, indent=1, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
