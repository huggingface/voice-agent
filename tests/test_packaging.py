"""The published package: its name, its commands and what the wheel contains."""
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
COMMANDS = ("hf-voice-agent", "voice-agent")


def test_uvx_command_matches_the_package_name():
    # `uvx <package>` runs the command named like the package; anything else needs `uvx --from`.
    scripts = PROJECT["scripts"]
    assert PROJECT["name"] in scripts
    assert {scripts[c] for c in COMMANDS} == {"voice_agent.app:main"}


@pytest.fixture(scope="session")
def wheel(request, tmp_path_factory):
    dist = request.config.getoption("--dist")
    if dist is None:
        if shutil.which("uv") is None:
            pytest.skip("uv is not installed")
        dist = tmp_path_factory.mktemp("dist")
        subprocess.run(["uv", "build", "--wheel", "--out-dir", str(dist), str(ROOT)], check=True)
    wheels = list(Path(dist).glob("hf_voice_agent-*.whl"))
    assert len(wheels) == 1, f"expected one hf_voice_agent wheel in {dist}, found {wheels}"
    return wheels[0]


def test_wheel_ships_the_face_and_both_commands(wheel):
    with zipfile.ZipFile(wheel) as z:
        names = set(z.namelist())
        entry_points = z.read(next(n for n in names if n.endswith(".dist-info/entry_points.txt"))).decode()
    # Everything under src/voice_agent has to travel, including the non-Python files the app reads at runtime.
    shipped = {p.relative_to(ROOT / "src").as_posix() for p in (ROOT / "src/voice_agent").rglob("*")
               if p.is_file() and "__pycache__" not in p.parts}
    assert shipped <= names, f"missing from the wheel: {sorted(shipped - names)}"
    assert any(n.endswith(".html") for n in shipped) and "voice_agent/TOOLSKILL.md" in shipped
    for command in COMMANDS:
        assert f"{command} = voice_agent.app:main" in entry_points


def test_wheel_declares_and_ships_the_licence(wheel):
    with zipfile.ZipFile(wheel) as z:
        names = z.namelist()
        metadata = z.read(next(n for n in names if n.endswith(".dist-info/METADATA"))).decode()
        licence = z.read(next(n for n in names if n.endswith(".dist-info/licenses/LICENSE"))).decode()
    assert "License-Expression: Apache-2.0" in metadata
    assert "Apache License" in licence and "Version 2.0" in licence


def test_installed_wheel_starts_with_either_command(wheel, tmp_path):
    if shutil.which("uv") is None:
        pytest.skip("uv is not installed")
    venv = tmp_path / "venv"
    subprocess.run(["uv", "venv", "--python", sys.executable, str(venv)], check=True)
    bin_dir = venv / ("Scripts" if sys.platform == "win32" else "bin")
    subprocess.run(["uv", "pip", "install", "--python", str(bin_dir / "python"), str(wheel)], check=True)
    for command in COMMANDS:
        # Run outside the checkout, so the import comes from the installed wheel.
        out = subprocess.run([str(bin_dir / command), "--help"], cwd=tmp_path, capture_output=True, text=True)
        assert out.returncode == 0, out.stderr
        assert "Local voice agent" in out.stdout
        bridge_help = subprocess.run([str(bin_dir / command), "bridge", "--help"], cwd=tmp_path, capture_output=True, text=True)
        assert bridge_help.returncode == 0, bridge_help.stderr
        assert "attach" in bridge_help.stdout and "ask" in bridge_help.stdout
        bridge_prompt = subprocess.run([str(bin_dir / command), "bridge", "prompt"], cwd=tmp_path, capture_output=True, text=True)
        assert bridge_prompt.returncode == 0, bridge_prompt.stderr
        assert "voice-agent bridge attach" in bridge_prompt.stdout


def test_only_a_pushed_tag_can_upload():
    # A manual run of the publish workflow can be dispatched against a version tag; it must stay build-only.
    path = ROOT / ".github/workflows/publish.yml"
    if not path.exists():
        pytest.skip("the workflow is not part of the sdist")
    workflow = path.read_text()
    publish_job = workflow.split("\n  publish:\n", 1)[1]
    assert "if: github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v')" in publish_job
