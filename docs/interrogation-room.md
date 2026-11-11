# Interrogation room UI

The browser half of the HF Space experiment, in `spaces/interrogation/room/`. It is plain HTML, CSS
and JavaScript with no build step, served by the backend in
[interrogation-backend.md](interrogation-backend.md):

```sh
python -m voice_agent.interrogation --static spaces/interrogation/room
```

| File | What it does |
| --- | --- |
| `index.html` | The scene, the case-file folder, the start card. |
| `room.css` | Layout on a 1280×720 stage of 14 px cells, scaled to the window. |
| `room.js` | Draws the room, fills the file from `/api/case`, streams audio over `/ws`. |
| `art/ren-calder-*.png` | listener-cx's 32×32 sprite frames: `idle`, `talk-1`, `talk-2`. |

How it plays:

- **ENTER THE ROOM** creates the audio context, asks for the microphone and only then opens `/ws`.
  Without a microphone the game still works by typing.
- The **case file** on the desk opens as a folder. **SHOW REN** sends the slip's text as the
  detective's line and stamps the slip SHOWN.
- The **tape recorder** is the microphone: red light on while listening; a click pauses it.
  Audio goes up as 100 ms PCM16 chunks at 24 kHz, resampled from the context rate.
- Ren's mouth loops `idle → talk-1 → talk-2 → talk-1` (140 ms) only while his audio is playing.
- On `barge_in` the room stops his queued audio and sends one `truncate` per cut item with the
  milliseconds that were actually played; `assistant_heard` then crosses out the unheard rest.
- `game.stress` adds a sweat drop per level (a slight shake at 3); `game.won` fills the meter,
  stamps the file CONFESSED and freezes the clock at CASE CLOSED. The conversation stays open.
- **DIALOGUE** opens an optional drawer with the conversation so far.

Fonts load from Google Fonts. Everything in the room folder is public; keep it to page assets.

## Checks

```sh
uv run --with playwright --with pytest python -m pytest -q tests/test_interrogation_room.py
```

This runs the room in Chromium on the real backend against a local fake voice service, with
Chromium's fake microphone. It checks that nothing connects before ENTER, the file contents,
SHOW, stress, the talking frames, an interruption's `truncate`, and winning while still talking.
No model is called.
