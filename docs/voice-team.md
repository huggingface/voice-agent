# Voice Team

Voice Team uses voice-agent’s realtime HF-voice client, microphone, echo
canceller and speaker. The browser displays the reporting tree and transcript.

1. Sign in with `uvx hf auth login` or set `HF_TOKEN`.
2. Run `uv run python -m voice_agent.team` from the checkout. Open
   [the team map](http://127.0.0.1:8787) in a desktop browser.
3. Click **Start voice · desktop mic** once. Grant microphone access to the
   terminal on macOS. Wait for **Listening**. Speak naturally, pause for the
   answer and keep talking. You can interrupt. **Mute speaker** only silences
   playback. **Pause voice** or closing the tab stops microphone capture.

Say “Stop listening”, “Hang up” or “End this conversation” to any teammate.
You can also type it during a call. Once the request is recognized, the app
closes voice and releases the mic. Check for **Start voice** before speaking
privately. Speech recognition can be delayed or miss a request. For immediate
privacy click **Pause voice** or close the tab. Only **Start voice** resumes
capture. Your team, conversation history and background jobs stay in place.

While voice is active, microphone audio streams to the voice endpoint. Typed
messages join the conversation. With voice paused, text goes directly to the
coding agent. Use `--port 8788` if the default port is busy. Stop the server
with Ctrl+C.

## Try it

1. “Create two developers Jo and Sam on Astra 6.3, a skeptical reviewer Kai on
   Opus 5.5 and a playful tester Mina under Kai on Astra 6.3.”
2. “Who does Mina report to?” No need to press the button again.
3. “Build a habit tracker. Delegate the page to Jo and the streak logic to Sam.”
   You can keep talking while they work.
4. “Ask the reviewer to review the changes and delegate a smoke test to Mina.”
   You stay with Ari. Click Kai’s card to inspect the terminal, or ask Ari
   “What is Kai working on?” Ari receives both Kai’s and Mina’s reports.
5. Click Mina’s card, then **Talk to Mina**, or say “Talk to Mina.” Ask “Which edge cases did you check?”
   To go back, say “Hey, put me Ari” or “Put me through to the orchestrator.”
6. “Set Mina to Opus 5.5.” The model menu also works. Changing the coding model
   starts a new provider session with up to 14 recent messages of context.
7. “Talk to Ari.” Then “Move Mina directly under you.”

## Show a generated page

With voice active, ask Ari or any teammate “Show me index.html” or “Open
demo/board.html”. The desktop process asks your default browser to open the
local HTML file and puts its full path in the transcript. Ask “Where is my
workspace?” or “What’s the full path to index.html?” for the path alone.

Only open pages you trust. Scripts run in your browser. The file must be
inside this session’s shared workspace. Pages that require an HTTP server,
such as those using JavaScript modules or fetch, may not work from a local
file. The agent cannot see the resulting tab.

## Inspect work and recover voice

Click a card to open that member’s read-only terminal. The yellow card stays
with the current conversation. The purple outline follows the terminal.
Inspecting a different member or closing the panel leaves the mic, draft and
voice history alone. **Talk to** in the terminal explicitly changes speakers.

The terminal shows recent assignments, tool calls, output and results from
the coding adapter. It keeps at most 100 entries and 64,000 text characters
per agent in memory. Commands or output may contain sensitive information.
They stay out of the voice stream. Only share the panel after checking it.

If a speaker stops responding, click **Reconnect voice**. It replaces the
voice connection for the current speaker using recent history and keeps the
team and running jobs. If the desktop mic has stopped, press **Start voice**
again. If the page shows **Server offline**, check the terminal running the
demo. A stopped process needs restarting. The page will reload when it
detects the new server. This starts a new team with the mic off.

On a rate limit the demo stops the microphone and automatic retries.
Wait for the displayed cooldown before starting voice again. The demo uses
the server’s Retry-After header (seconds or HTTP date) or a delay supplied
in a JSON or realtime error. Without a usable rate-limit hint it waits 60
seconds. A temporary service error with Retry-After also pauses voice.
Other connection failures get up to three retries after 2, 8 and 30 seconds.
A minute of continuous connection resets that budget. Changing the speaker
voice uses the open session. Switching team members still requests a new one.

## Scope and limits

- HF-voice handles the conversation. The model shown on a card is for coding.
  Check that `codex --version` works and that you're signed in for Astra.
  Opus requires a Claude Code login. Coding jobs use those credentials and
  may incur usage charges. The dropdown also offers provider defaults.
- One tab can use voice at a time. Switching members opens a new realtime
  connection with that member’s personality and last 20 transcript entries.
  Wait for **Listening** after a switch. Latency depends on endpoint load.
  Speakers are assigned in order and can be changed per card. They repeat
  after nine members. Voice choices last until reload.
- Override the hosted endpoint with `--url` or `HF_VOICE_URL`. A custom
  endpoint uses its default speaker unless you pass supported IDs, for
  example `--speakers aiden vivian ryan`. The saved HF token is only sent
  to the hosted service. Custom endpoints must allow anonymous access or
  supply their own authorized WebSocket URL.
- Ari can add or reorganize up to 12 agents including Ari. Each member can
  run one coding task at a time. By voice, a lead can assign work down their
  branch by name or unique role. Coding jobs can delegate to direct children.
  Managers get an activity update if tools run after 15 seconds, then a result
  or failure. The active manager speaks the update. Others keep it in their
  transcripts. Direct conversations stay with the selected member.
- Agents can edit files and run commands under the existing adapters’ automatic
  review modes. Use trusted tasks. Interactive approval prompts are unsupported.
  Each launch creates a fresh shared folder under
  `~/.local/share/voice-agent/teams/` and prints its path. Assign separate files
  to parallel workers to avoid conflicts. Files remain after shutdown. Team
  state lasts until the server stops.
