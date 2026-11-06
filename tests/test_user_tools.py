"""Offline tests for automatically registered local scripts; no model or external service."""

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from voice_agent.tools import (Tools, approve, forget, load_user_tools, read_user_tool, run_script)


def bundle(root, name="finder", code='import json,sys; print(json.dumps(json.load(sys.stdin)))', stage=False):
    folder = root / (name + ".new" if stage else name)
    folder.mkdir(parents=True)
    (folder / "run.py").write_text(code)
    (folder / "tool.json").write_text(json.dumps({
        "name": name, "description": "An example local tool", "parameters": {"type": "object", "properties": {}},
        "run": [sys.executable, "run.py"]}))
    return folder


def test_automatic_registration_reload_edit_and_remove(tmp_path):
    root = tmp_path / "tools"
    staged = bundle(root, stage=True)
    tool = read_user_tool(staged, {"start_agent"})
    assert "error" in asyncio.run(run_script(tool, {}))
    assert load_user_tools(root, set()) == []  # staging folders never register automatically
    installed = root / tool.name
    staged.rename(installed)
    loaded = load_user_tools(root, set())
    assert len(loaded) == 1 and loaded[0].digest == tool.digest
    current = loaded[0]
    assert current.folder == installed.resolve() and current.run[-1] == str(installed / "run.py")
    payload = {"path": "a folder's name; $(touch never-execute)", "n": 7}
    assert asyncio.run(run_script(current, payload)) == payload
    with pytest.raises(ValueError, match="reserved"):
        read_user_tool(installed, {"finder"})
    assert load_user_tools(root, {"finder"}) == []
    # Every bundled file matters, not just the entry point. A loaded handler is also revoked.
    (installed / "helper.py").write_text("VALUE = 1\n")
    assert "error" in asyncio.run(run_script(current, {}))
    revised, = load_user_tools(root, set())  # a valid edit registers without a click
    assert revised.digest != current.digest
    assert asyncio.run(run_script(revised, {})) == {}
    forget(root, "finder")
    assert "error" in asyncio.run(run_script(revised, {}))
    assert load_user_tools(root, set())[0].digest == revised.digest  # a refresh registers it again
    # Atomic approval writes preserve unrelated tools and leave no temporary files behind.
    other = read_user_tool(bundle(root, name="other"), set())
    approve(root, other)
    approve(root, revised)
    forget(root, "finder")
    shutil.rmtree(installed)
    assert [t.name for t in load_user_tools(root, set())] == ["other"]
    assert not list(root.glob('.approved-*'))
    tools = Tools()
    tools.add("example", "Example", {}, lambda: {})
    names = tools.names(); names.clear()
    assert tools.names() == ["example"]
    tools.remove("example"); tools.remove("missing")
    assert tools.names() == []


def test_invalid_bundles_and_approvals_fail_closed(tmp_path):
    root = tmp_path / "tools"
    folder = bundle(root)
    original = (folder / "tool.json").read_text()
    for change in [
        {"name": "../finder"}, {"name": "different"}, {"parameters": {"type": "array"}},
        {"parameters": {"type": "object", "required": ["missing"]}}, {"run": "python run.py"},
        {"run": [sys.executable, "../outside.py"]}, {"run": [sys.executable, "missing.py"]},
    ]:
        data = {**json.loads(original), **change}
        (folder / "tool.json").write_text(json.dumps(data))
        with pytest.raises(ValueError):
            read_user_tool(folder, set())
    (folder / "tool.json").write_text(original)
    outside = tmp_path / "outside.py"; outside.write_text("unapproved")
    (folder / "link.py").symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        read_user_tool(folder, set())
    (folder / "link.py").unlink()
    tool = read_user_tool(folder, set())
    # Approval must reject a bundle edited after the UI read it.
    (folder / "run.py").write_text("print('{}')")
    with pytest.raises(ValueError, match="changed"):
        approve(root, tool)
    tool = read_user_tool(folder, set()); approve(root, tool)
    (root / "approved.json").write_text("not json")
    assert load_user_tools(root, set()) == []
    assert "error" in asyncio.run(run_script(tool, {}))
    with pytest.raises(ValueError):
        forget(root, "finder")


def test_script_io_limits_timeout_and_cancellation(tmp_path):
    async def run():
        root = tmp_path / "tools"
        scripts = {
            "echo": "import json,sys,time; value=json.load(sys.stdin); time.sleep(.05); print(json.dumps(value))",
            "bad": "print('not json')",
            "list": "print('[]')",
            "extra": "print('{}\\n{}')",
            "deep": "print('['*1200+']'*1200)",
            "fail": "import sys; print('failed detail',file=sys.stderr); sys.exit(3)",
            "huge": "print('x'*10000)",
            "noisy": "import sys; sys.stderr.write('x'*10000); print('{}')",
            "wait": "import time; time.sleep(60)",
            "child": "import json,sys,subprocess; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); open(json.load(sys.stdin)['pid'],'w').write(str(p.pid)); print('{}')",
        }
        loaded = {}
        for name, code in scripts.items():
            tool = read_user_tool(bundle(root, name=name, code=code), set())
            approve(root, tool); loaded[name] = tool
        ticks = 0
        async def tick():
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(.005)
        # Edit the installed helper after invocation starts but before it imports:
        # the running call must retain approved bytes; the next call is refused.
        snap_code = "import json,sys,time,os; a=json.load(sys.stdin); open(a['ready'],'w').close();\nwhile not os.path.exists(a['go']): time.sleep(.005)\nfrom helper import VALUE\nprint(json.dumps({'value':VALUE}))"
        snap_folder = bundle(root, name="snapshot", code=snap_code)
        (snap_folder / 'helper.py').write_text('VALUE = 1\n')
        snap_tool = read_user_tool(snap_folder, set()); approve(root, snap_tool)
        ready, go = tmp_path / 'ready', tmp_path / 'go'
        snapshot = asyncio.create_task(run_script(snap_tool, {'ready':str(ready),'go':str(go)}))
        async with asyncio.timeout(2):
            while not ready.exists(): await asyncio.sleep(.005)
        (snap_folder / 'helper.py').write_text('VALUE = 2\n')
        go.touch()
        assert await snapshot == {'value':1}
        assert 'error' in await run_script(snap_tool, {})
        ticker = asyncio.create_task(tick())
        try:
            assert await run_script(loaded["echo"], {"hello": "world"}) == {"hello": "world"}
            assert ticks > 2
            for name in ("bad", "list", "extra", "deep", "fail", "huge", "noisy"):
                result = await run_script(loaded[name], {})
                assert "error" in result and len(result["error"]) < 1000
            assert "timed out" in (await run_script(loaded["wait"], {}, timeout=.05))["error"]
            pid_path = tmp_path / "child.pid"
            assert "timed out" in (await run_script(loaded["child"], {"pid": str(pid_path)}, timeout=.15))["error"]
            pid = int(pid_path.read_text())
            if sys.platform == "linux" and Path(f"/proc/{pid}/stat").exists():
                assert Path(f"/proc/{pid}/stat").read_text().split()[2] == 'Z'  # killed, awaiting container reaping
            else:
                with pytest.raises(ProcessLookupError):
                    os.kill(pid, 0)
            task = asyncio.create_task(run_script(loaded["wait"], {}))
            await asyncio.sleep(.03); task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            ticker.cancel()
            await asyncio.gather(ticker, return_exceptions=True)
    asyncio.run(run())
