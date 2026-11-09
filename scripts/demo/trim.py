"""Cut a demo recording down to what happens, using the timeline the app wrote in demo mode.

    uv run scripts/demo/trim.py demos/out/timeline.jsonl recording.mov demo.mp4
    uv run scripts/demo/trim.py ... --fast 8      # long quiet stretches (a job at work) play 8x instead of being cut

Kept: every scripted line, every stretch of the agent's voice, and keep_start/keep_end spans the
director marked, each padded by --pad. Cut: the dead air between them, down to --gap, and the
takes the director marked with drop_start/drop_end.

The timeline uses the Mac's clock and the recording its own, so they are lined up by finding the
first scripted line (its WAV is named in the timeline) in the recording's audio. Give --offset (the
time in the recording at which that line starts) for a recording without sound.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

import numpy as np

RATE = 8000  # enough to line up speech


def spans(events: list[dict], kind: str) -> list[tuple[float, float]]:
    """[start, end] pairs from events with a start and end, or from kind_start / kind_end marks."""
    out = [(e["start"], e["end"]) for e in events if e["kind"] == kind and "start" in e]
    opened = None
    for e in events:
        if e["kind"] == f"{kind}_start":
            opened = e["t"]
        elif e["kind"] == f"{kind}_end" and opened is not None:
            out.append((opened, e["t"]))
            opened = None
    return out


def segments(events: list[dict], pad: float = 0.3, gap: float = 0.6, fast: float = 0,
             fast_after: float = 4.0) -> list[tuple[float, float, float]]:
    """(start, end, speed) to keep, in timeline time, in order.

    Speech and kept spans, padded and merged when closer than ``gap``; the pauses between them
    shrink to ``gap``, or with ``fast`` > 1, pauses longer than ``fast_after`` play at that speed.
    Dropped spans are removed from everything.
    """
    active = sorted((a - pad, b + pad) for a, b in spans(events, "say") + spans(events, "agent") + spans(events, "keep"))
    merged: list[list[float]] = []
    for a, b in active:
        if merged and a <= merged[-1][1] + gap:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    out: list[tuple[float, float, float]] = []
    for i, (a, b) in enumerate(merged):
        if i and fast > 1:
            prev = merged[i - 1][1]
            if a - prev > fast_after:
                out.append((prev, a, fast))  # the quiet stretch, sped up
            else:
                out.append((prev, a, 1.0))
        elif i:
            out.append((a - gap, a, 1.0))  # a short beat of the pause, then on
        out.append((a, b, 1.0))
    for d0, d1 in spans(events, "drop"):
        cut = []
        for a, b, s in out:
            if b <= d0 or a >= d1:
                cut.append((a, b, s))
            else:
                if a < d0:
                    cut.append((a, d0, s))
                if b > d1:
                    cut.append((d1, b, s))
        out = cut
    return [(a, b, s) for a, b, s in out if b - a > 0.05]


def decode(path: Path, start: float = 0, seconds: float | None = None) -> np.ndarray:
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-ss", str(start), "-i", str(path)]
    cmd += ["-t", str(seconds)] if seconds else []
    raw = subprocess.run(cmd + ["-vn", "-ac", "1", "-ar", str(RATE), "-f", "f32le", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.float32)


def locate(needle: np.ndarray, hay: np.ndarray) -> tuple[float, float]:
    """Where ``needle`` starts in ``hay`` (seconds) and how clearly (normalised correlation, 0..1)."""
    n = len(hay) + len(needle)
    size = 1 << (n - 1).bit_length()
    corr = np.fft.irfft(np.fft.rfft(hay, size) * np.conj(np.fft.rfft(needle, size)), size)[: len(hay) - len(needle) + 1]
    at = int(np.argmax(corr))
    window = hay[at:at + len(needle)]
    score = corr[at] / (np.linalg.norm(needle) * np.linalg.norm(window) + 1e-9)
    return at / RATE, float(score)


def has_audio(path: Path) -> bool:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True, check=True).stdout
    return bool(out.strip())


def atempo(speed: float) -> str:
    parts = []
    while speed > 2:
        parts.append("atempo=2")
        speed /= 2
    return ",".join(parts + [f"atempo={speed:g}"])


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("timeline", type=Path)
    p.add_argument("recording", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--pad", type=float, default=0.3, help="seconds kept before and after speech")
    p.add_argument("--gap", type=float, default=0.6, help="longest pause left between speech")
    p.add_argument("--fast", type=float, default=0, help="play long pauses this many times faster instead of cutting them")
    p.add_argument("--fast-after", type=float, default=4.0, help="pauses longer than this are sped up (with --fast)")
    p.add_argument("--offset", type=float, help="where the first scripted line starts in the recording, in seconds")
    p.add_argument("--search", type=float, default=600, help="seconds of the recording searched for the first line")
    a = p.parse_args()

    events = [json.loads(line) for line in a.timeline.read_text().splitlines() if line.strip()]
    says = [e for e in events if e["kind"] == "say"]
    if not says:
        sys.exit("the timeline has no scripted lines")
    first = says[0]
    audio = has_audio(a.recording)
    if a.offset is None:
        if not audio:
            sys.exit("the recording has no sound: give --offset")
        if not first.get("wav") or not Path(first["wav"]).exists():
            sys.exit(f"can't find the first line's WAV ({first.get('wav')!r}): give --offset")
        at, score = locate(decode(Path(first["wav"])), decode(a.recording, 0, a.search))
        print(f"first line found at {at:.2f} s in the recording (match {score:.2f})")
        if score < 0.3:
            sys.exit("the first line isn't clearly in the recording's sound: give --offset")
        a.offset = at
    shift = a.offset - first["start"]  # recording time = timeline time + shift
    keep = [(max(0.0, s + shift), e + shift, speed) for s, e, speed in segments(events, a.pad, a.gap, a.fast, a.fast_after)]
    keep = [(s, e, speed) for s, e, speed in keep if e > s]
    if not keep:
        sys.exit("nothing to keep")

    graph = []
    for i, (s, e, speed) in enumerate(keep):
        graph.append(f"[0:v]trim=start={s:.3f}:end={e:.3f},setpts=(PTS-STARTPTS)/{speed:g}[v{i}]")
        if audio:
            tempo = f",{atempo(speed)},volume=0" if speed != 1 else ""
            graph.append(f"[0:a]atrim=start={s:.3f}:end={e:.3f},asetpts=PTS-STARTPTS{tempo}[a{i}]")
    pairs = "".join(f"[v{i}]" + (f"[a{i}]" if audio else "") for i in range(len(keep)))
    graph.append(f"{pairs}concat=n={len(keep)}:v=1:a={int(audio)}[v]" + ("[a]" if audio else ""))
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(a.recording), "-filter_complex", ";".join(graph),
           "-map", "[v]"] + (["-map", "[a]"] if audio else []) + ["-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p"]
    cmd += (["-c:a", "aac", "-b:a", "160k"] if audio else []) + ["-movflags", "+faststart", str(a.out)]
    subprocess.run(cmd, check=True)
    total = sum((e - s) / speed for s, e, speed in keep)
    print(f"{a.out}: {len(keep)} pieces, {total:.1f} s")


if __name__ == "__main__":
    main()
