"""scripts/demo/trim.py: which parts of a demo recording are kept, sped up or cut."""

import importlib.util
from pathlib import Path

import numpy as np

spec = importlib.util.spec_from_file_location("trim", Path(__file__).parents[1] / "scripts/demo/trim.py")
trim = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trim)


def ev(kind, start=None, end=None, t=None):
    e = {"kind": kind, "t": t if t is not None else start}
    if start is not None and end is not None:
        e.update(start=start, end=end)
    return e


def test_pauses_shrink_to_the_gap_and_speech_is_padded():
    events = [ev("say", 10, 12), ev("agent", 13, 15), ev("say", 30, 31), ev("agent", 40, 42)]
    got = [tuple(round(x, 6) for x in s) for s in trim.segments(events, pad=0.3, gap=0.6)]
    # 12.3 -> 12.7 is closer than the gap: one piece; the long pauses become 0.6 s beats
    assert got == [(9.7, 15.3, 1.0), (29.1, 29.7, 1.0), (29.7, 31.3, 1.0), (39.1, 39.7, 1.0), (39.7, 42.3, 1.0)]
    assert sum(b - a for a, b, _ in got) < 32.6 - 9.7  # shorter than the raw stretch


def test_long_pauses_can_play_fast_instead_and_marked_takes_are_dropped():
    events = [ev("say", 0, 1), ev("agent", 2, 3), ev("agent", 63, 64),
              ev("drop_start", t=70), ev("say", 71, 72), ev("drop_end", t=73), ev("keep_start", t=80), ev("keep_end", t=85)]
    got = trim.segments(events, pad=0, gap=0.5, fast=8, fast_after=4)
    assert (3, 63, 8) in got  # a job at work: kept, at 8x
    assert (1, 2, 1.0) in got  # a short pause plays as it was
    assert not [s for s in got if s[0] < 72 and s[1] > 71]  # the dropped take is gone
    assert got[-1] == (80, 85, 1.0)  # a marked quiet span is kept


def test_locate_finds_the_first_line_in_the_recording():
    rng = np.random.default_rng(0)
    line = rng.standard_normal(trim.RATE // 2).astype(np.float32)
    recording = np.concatenate([0.05 * rng.standard_normal(3 * trim.RATE), line, np.zeros(trim.RATE)]).astype(np.float32)
    at, score = trim.locate(line, recording)
    assert abs(at - 3.0) < 1e-3 and score > 0.9
    assert trim.atempo(8) == "atempo=2,atempo=2,atempo=2"
