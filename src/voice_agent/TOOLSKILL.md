# Building a tool for the voice assistant

The user talks to a voice assistant. You are making it a new **tool**: a small program it can call
directly, in under a second, without starting a coding job. Keep tools small and do one thing well.

## Where

All tools live in the folder you were started in (`~/.local/share/voice-agent/tools/`), one folder each:

```
tools/
  finder/
    tool.json
    run
```

The folder name is the tool's name: lowercase letters, digits and `_`, starting with a letter
(e.g. `finder`, `spotify_volume`). Pick a short one. Work only inside that tool's folder.

## The two files

**`tool.json`** tells the voice model what the tool does and how to call it:

```json
{
  "name": "finder",
  "description": "Open a folder or reveal a file in Finder.",
  "parameters": {
    "type": "object",
    "required": ["path"],
    "properties": {
      "path": {"type": "string", "description": "Folder or file, e.g. ~/Downloads"},
      "reveal": {"type": "boolean", "description": "Select the file instead of opening it"}
    }
  },
  "run": ["./run"]
}
```

- `name` must equal the folder name.
- `description` is one short line; the voice model reads it to decide when to call the tool.
- `parameters` is a JSON Schema object. Keep the arguments few and simple; the voice model fills them in.
- `run` is the command to start, relative to the tool's folder.

**`run`** is an executable script in any language already on this machine (sh, python3, osascript, ...):

- it reads **one JSON object** of arguments on stdin;
- it prints **one JSON object** on stdout: a short result the assistant can say, e.g. `{"opened": "~/Downloads"}`,
  or `{"error": "No such folder: ~/Downlods"}`;
- it finishes in well under **20 seconds** (it is stopped after 20) and prints less than about 4 KB;
- it exits 0 on success.

## Rules

- Don't install anything system-wide and don't change settings outside the tool's folder. If the tool
  would need a new dependency, ask the user first.
- Never print secrets. Don't hard-code tokens; read them from the environment if the user asks for that.
- Expand `~` in paths yourself.
- Keep everything the tool needs in its folder (no symlinks), and keep anything it writes **outside** it,
  e.g. in `~/.local/share/voice-agent/tool-data/<name>/`. The folder is checked on every call; a changed
  file turns the tool off until the user adds it again.
- Call other files by a relative path from `run`, e.g. `"run": ["python3", "run.py"]`.
- On macOS, the first time a tool controls another app (Finder, Music, ...) the system asks for permission.
  That is expected; mention it in your final message.

## Test it

Run it once or twice with sample arguments, exactly as the assistant will:

```sh
cd ~/.local/share/voice-agent/tools/finder
echo '{"path": "~/Downloads"}' | ./run
```

Check that it prints one JSON object and exits 0, and that a bad argument gives `{"error": ...}`.

## When you are done

Say in one sentence what the tool does. When your job ends, the app loads the tool and the voice agent
can call it. Changing a tool later works the same way: edit its files and test again; the changed version
loads when the job ends. To delete a tool, remove its folder.
