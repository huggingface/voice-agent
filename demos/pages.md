# Pages: the agent builds itself a tool, then reviews and edits a document

Setup: Pages is open with a one-page draft in front (any essay or memo with a weak first
paragraph). No `pages` tool in `~/.local/share/voice-agent/tools/` yet.

The director follows the steps in order. `say:` lines are rendered by `scripts/demo/tts.py`;
`expect:` says what has to happen before moving on. If it doesn't, see DIRECTOR.md.

1. say: Hey! I'd like you to be able to read and edit my Pages documents. Can you make yourself a tool for that?
   wait: turn
   expect: it starts a Claude Code job to build the tool.

2. wait: job
   expect: the job finishes and the agent says the pages tool is ready.

3. say: Great. Which document do I have open right now?
   wait: turn
   expect: it calls the new tool and names the document that is open in Pages.

4. say: Can you read it and give me your honest feedback? Just two or three points.
   wait: turn
   expect: two or three specific points about the text, not generic advice.

5. say: Good point about the opening. Can you rewrite the first paragraph to make it punchier?
   wait: turn
   expect: the first paragraph changes in the Pages window and the agent says what it changed.

6. say: That's much better. Thanks!
   wait: turn
   expect: a short reply.
