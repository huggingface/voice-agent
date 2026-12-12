# Voice Team

Run `uv run python -m voice_agent.team` from the checkout. Open
[the team map](http://127.0.0.1:8787) in a desktop browser with Web Speech
support. Use `--port 8788` if the default port is busy. The server listens on
loopback. Stop it with Ctrl+C.

Ari starts on Astra 6.3. Check that `codex --version` works and that you're
signed in. Opus requires a Claude Code login. The dropdown also offers each
provider's default if your account doesn't have the named model. Each turn
uses the selected provider's credentials and can incur usage charges.

## Try it

Press **Talk to Ari**, allow the microphone, then speak one instruction at a
time. A pause ends the utterance. The text field accepts the same commands.

1. “Create two developers Jo and Sam on Astra 6.3, a reviewer Kai on Opus 5.5
   and a tester Mina under Kai on Astra 6.3.”
2. “Build a habit tracker. Delegate the page to Jo and the streak logic to
   Sam.” Wait for both cards to finish. Click a card to read its own results.
3. “Talk to Kai.” Then “Review the changes and delegate a smoke test to Mina.”
4. “Talk to Mina.” Then “Which edge cases did you check?”
5. “Set Mina to Opus 5.5.” You can also say “Astra 6.3” to change the selected
   agent, or use the model menu. A change starts a new provider session with
   up to 14 recent messages of context. The visible transcript stays intact.
6. “Talk to Ari.” Then “Move Mina directly under you.”

## Scope and limits

- This is a separate browser demo. Speech recognition can send audio to your
  browser vendor. Use text if recognition is unavailable. English voices are
  assigned in browser order and can be changed per card. Voices repeat if
  there are too few. Only new replies from the selected agent are spoken.
- Ari can add or reorganize up to 12 agents including Ari. A card represents a
  configured agent. Its first message or assignment starts its native session.
  Each agent handles one turn at a time, can delegate to direct children, and
  receives their reports in its transcript. Ask for a summary after they finish.
  The model generates the plan, so check the resulting cards and assignments.
- Agents can edit files and run commands under the existing adapters’ automatic
  review modes. Use trusted tasks. Interactive approval prompts are unsupported.
  Each launch creates a fresh shared folder under
  `~/.local/share/voice-agent/teams/` and prints its path. Assign separate files
  to parallel workers to avoid conflicts. Files remain after shutdown. Team
  state lasts until the server stops. Voice menu choices last until reload.
