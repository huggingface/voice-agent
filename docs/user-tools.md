# Local user-tool bundles

The app starts the build job and registers the result. This module supplies validation, a digest record
and async execution; it never launches a coding agent itself.

A bundle is a folder named after its tool, under `TOOLS_DIR` (default
`~/.local/share/voice-agent/tools/`). For example, `finder/tool.json`:

```json
{
  "name": "finder",
  "description": "Open a folder in Finder or reveal a file.",
  "parameters": {
    "type": "object",
    "properties": {"path": {"type": "string"}},
    "required": ["path"]
  },
  "run": ["python3", "run.py"]
}
```

`run.py` reads a JSON object from stdin and prints exactly one JSON object to stdout. Diagnostics go to
stderr. Commands run as argv, with the bundle as cwd; there is no implicit shell interpolation. The
entry point can be an executable `./run` or a bundled script passed to an installed interpreter such
as `python3`, `node`, `bash` or `osascript`. Bundled paths must be relative; the reader resolves them
against the folder. A run command must reference a bundled file. This is local code with the user's
permissions, not a sandbox. External interpreters, system utilities and installed dependencies are
outside the bundle hash.

## Build and load

A tool is built, changed or deleted by an ordinary coding job: the voice model calls `start_agent` with
cwd `TOOLS_DIR` and a task that starts with "Read TOOLSKILL.md first" (`src/voice_agent/TOOLSKILL.md`,
the brief for the coding agent). The job works in `<name>/` directly. There is no separate approval
step: the user asked for the tool, and the job ran under its agent's usual permission checks.

1. At startup and after every job, `App._sync_tools()` reads each `<name>/` with
   `read_user_tool(folder, reserved)` (built-in names are refused). A valid new or changed tool is
   recorded with `approve(root, tool)` and registered; the voice session gets the new tool list
   (`set_tools()`). Broken folders are unregistered and reported once; folders that are gone are
   unregistered and `forget`-ten.
2. At every call `run_script(tool, args)` copies and rechecks the bundle and the record in a worker
   thread, and runs the copy. A bundle edited outside a job returns an error until the next job ends.

`read_user_tool` also accepts a matching `<name>.new/` staging folder, for callers that build beside the
installed copy; `load_user_tools` never loads those.

The digest covers every regular file's relative path, bytes and executable bits. It does not include
the containing folder's absolute path, so installation by rename keeps the record. Symlinks and
special files are rejected. Scripts must keep mutable state and generated artifacts **outside**
their own bundle. Each invocation executes a private temporary copy of the recorded bytes, so editing
the installed tool during a call cannot change that call’s bundled imports. The copy is removed after
execution; writes inside it do not persist. Python bytecode writes are disabled. The record pins bundled
code, not arbitrary external dependencies or the files it reads/writes as part of its task.

`forget(root, name)` drops the record; a previously loaded handler then stops working. Missing, edited,
invalid or unrecorded tools are logged and skipped by `load_user_tools`; a broken record file fails
closed. The app's existing tools keep working.

## Limits and cleanup

- Names: `^[a-z][a-z0-9_]{1,30}$`; folder and manifest name must match. `.new` folders are never loaded.
- Description: 1–1024 characters. Manifest: at most 64 KiB.
- Bundle: at most 128 regular files, 256 total entries, and 4 MiB of file content.
- `run`: 1–32 argv strings, each at most 4096 characters; no NUL bytes or path traversal.
- Input: one JSON object, at most 64 KiB. Output: one JSON object, at most 4 KiB on stdout;
  stderr is capped separately at 4 KiB. NaN/Infinity and trailing non-JSON output are rejected.
- Execution: 20 s by default. Nonzero exit, bad output, overflow and timeout return `{"error": "…"}`.
  Cancellation propagates after cleanup. On POSIX, child processes run in a fresh process group,
  which is killed on completion, timeout, overflow or cancellation; no background helper is retained.

The runner drains capped pipes after aborting so a noisy script cannot stall cleanup. A deliberately
detached descendant can escape the owned process group; in that case client-side pipes are closed
after a short cleanup timeout. Persistent services belong outside this short-lived runner.
