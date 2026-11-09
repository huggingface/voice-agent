"""The director's remote for a voice-agent demo (see demos/DIRECTOR.md). Standard library only.

    python3 scripts/demo/ctl.py say demos/pages.md "Which document do I have open?"   # speak, then wait for the turn
    python3 scripts/demo/ctl.py say demos/pages.md "Make me a tool..." --wait none
    python3 scripts/demo/ctl.py wait job --timeout 900
    python3 scripts/demo/ctl.py state
    python3 scripts/demo/ctl.py answer allow          # or deny: the permission request in the bubble
    python3 scripts/demo/ctl.py drop 1731160000.123   # cut a failed take: from its say start until now
    python3 scripts/demo/ctl.py keep 1731160100 1731160110
    python3 scripts/demo/ctl.py mark end

A line not rendered yet is rendered first with tts.py, in the voice the script already uses.
Prints a short summary; --json prints the API's full answer.
"""

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).parent


def api(base: str, method: str, path: str, body: bytes | None = None, timeout: float = 1000) -> dict:
    req = urllib.request.Request(base + path, data=body, method=method,
                                 headers={"Content-Type": "application/json"} if body and body[:1] == b"{" else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return json.loads(e.read() or b"{}") | {"status": e.code}
    except urllib.error.URLError as e:
        sys.exit(f"the app isn't reachable at {base} ({e.reason}); is it running with --demo?")


def wav_for(script: Path, text: str) -> Path:
    manifest_path = script.with_suffix("") / "voice" / "manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    if text not in manifest:
        subprocess.run([sys.executable, str(HERE / "tts.py"), str(script), "--text", text], check=True,
                       stdout=subprocess.DEVNULL)
        manifest = json.loads(manifest_path.read_text())
    return (manifest_path.parent / manifest[text]).resolve()


def summary(result: dict) -> str:
    lines = []
    if "said" in result:
        lines.append(f"said ({result['seconds']} s, start {result['start']}): {result['said']}")
    for e in result.get("entries", []):
        if e["who"] in ("agent", "event"):
            lines.append(f"{e['who']}: {e['text']}")
    for j in result.get("jobs", []):
        lines.append(f"job {j.get('job_id')} ({j.get('agent')}): {j.get('state')}")
    if result.get("asking"):
        lines.append(f"ASKING: {result['asking'].get('text')}")
    for key in ("waited", "timed_out", "note", "error", "answered", "marked"):
        if key in result:
            lines.append(f"{key}: {result[key]}")
    return "\n".join(lines)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--base", default="http://127.0.0.1:8770")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="print the full answer")
    sub = p.add_subparsers(dest="cmd", required=True)
    add = lambda name: sub.add_parser(name, parents=[common])
    s = add("say")
    s.add_argument("script", type=Path)
    s.add_argument("text")
    s.add_argument("--wait", choices=["turn", "job", "none"], default="turn")
    s.add_argument("--timeout", type=float, default=300)
    w = add("wait")
    w.add_argument("until", choices=["turn", "job"], nargs="?", default="turn")
    w.add_argument("--timeout", type=float, default=300)
    st = add("state")
    st.add_argument("--after", type=int)
    add("answer").add_argument("choice", choices=["allow", "deny"])
    d = add("drop")
    d.add_argument("start", type=float)
    d.add_argument("end", type=float, nargs="?")
    k = add("keep")
    k.add_argument("start", type=float)
    k.add_argument("end", type=float)
    add("mark").add_argument("kind")
    a = p.parse_args()

    def wait(until: str, timeout: float) -> dict:
        return api(a.base, "GET", f"/demo/wait?for={until}&timeout={timeout:g}", timeout=timeout + 30)

    if a.cmd == "say":
        wav = wav_for(a.script, a.text)
        query = urllib.parse.urlencode({"text": a.text, "wav": str(wav)})
        result = api(a.base, "POST", f"/demo/say?{query}", wav.read_bytes())
        if a.wait != "none" and "error" not in result:
            result = {**result, **wait(a.wait, a.timeout)}
    elif a.cmd == "wait":
        result = wait(a.until, a.timeout)
    elif a.cmd == "state":
        result = api(a.base, "GET", "/demo/state" + (f"?after={a.after}" if a.after is not None else ""))
    elif a.cmd == "answer":
        result = api(a.base, "POST", "/demo/answer", json.dumps({"allow": a.choice == "allow"}).encode())
    elif a.cmd in ("drop", "keep"):
        end = a.end if a.end is not None else time.time()
        result = api(a.base, "POST", "/demo/mark", json.dumps({"kind": a.cmd, "start": a.start, "end": end}).encode())
    else:
        result = api(a.base, "POST", "/demo/mark", json.dumps({"kind": a.kind}).encode())
    print(json.dumps(result, indent=1) if a.json else summary(result))
    if "error" in result:
        sys.exit(1)


if __name__ == "__main__":
    main()
