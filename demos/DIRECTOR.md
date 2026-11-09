# Directing a demo

You are the director of a voice-agent demo recording. You play the user: you speak each line of
a demo script to the voice agent, wait for it to answer, check that it did what the script
expects, and adapt when it didn't. You never touch the keyboard or mouse. The operator only sets
up the screen, starts the recording, and stops it at the end.

You work through `scripts/demo/ctl.py`, a remote for the app's local demo API on
`127.0.0.1:8770`. That API only exists when the app runs with `--demo`, and its reference is the
docstring of `src/voice_agent/demo.py`. All commands run from the repo root.

## Before the run

1. Read the script (e.g. `demos/pages.md`). Check its setup line with the operator.
2. Render its lines: `python3 scripts/demo/tts.py demos/pages.md`. This needs `HF_TOKEN` or
   `hf auth login`. The first run designs the voice, and later lines reuse it. Rendering takes a
   few seconds per line.
3. Ask the operator to start the app in demo mode with a fresh folder,
   `voice-agent --demo demos/out/pages-1`, then to start the screen recording (Cap, with system
   audio on). Wait until `python3 scripts/demo/ctl.py state --json` shows `"connected": true`.

## Each step

- `say: <line>` plus `wait: turn`: run `python3 scripts/demo/ctl.py say demos/pages.md "<line>"`.
  It speaks the line, waits until the agent has answered and gone quiet, then prints what the
  agent said, job news, and job states. Note the `start` it prints, in case you need to drop the take.
- `wait: job`: run `python3 scripts/demo/ctl.py wait job --timeout 900`.

Then compare what you got with the step's `expect:`:

- **It did what was expected**, maybe in other words: go on.
- **`ASKING:` shows a permission request**: allow it with `ctl.py answer allow` when it is what the
  step needs, such as writing the new tool or running `osascript`. Otherwise run `ctl.py answer deny`
  and stop. Then wait again (`ctl.py wait job`).
- **It misunderstood, or answered badly**: say a rephrased line that keeps the step's meaning,
  `ctl.py say demos/pages.md "<rephrased>"`. Lines are rendered when first used, in the same voice.
  If the failed take shouldn't be in the film, cut it with `ctl.py drop <its say start>`, which cuts
  from then until now. Give each step at most two retries, then stop and tell the operator what
  happened.
- **`timed_out` or `no reply`**: check `ctl.py state`. If the agent is still busy, wait again;
  if it never heard the line, say it again.
- **Something on screen matters while nobody speaks** (a document changing, a job's terminal):
  mark it with `ctl.py keep <start> <end>`, so the trim doesn't cut it.

Rules: one line at a time, and only through `ctl.py say`, which always waits, so you never talk
over the agent. Don't improvise new content.

## After the run

1. `python3 scripts/demo/ctl.py mark end`. Ask the operator to stop the recording and tell you
   where the file is.
2. Cut the pauses with
   `uv run scripts/demo/trim.py demos/out/pages-1/timeline.jsonl <recording> demos/out/pages-1/demo.mp4`.
   Add `--fast 8` to keep a job's work as a time-lapse instead of cutting it.
3. Report each step: ok, retaken (why), or failed. Include the trimmed film's length.
