"""Passive CLI discovery: executable presence, without launch or login checks."""

import importlib.util
import os
import shutil
from pathlib import Path

from .backends import BACKENDS


def _claude_candidates():
    # The SDK prefers its packaged CLI, even when `claude` is not on PATH.
    spec = importlib.util.find_spec("claude_agent_sdk")
    if spec and spec.origin:
        name = "claude.exe" if os.name == "nt" else "claude"
        yield Path(spec.origin).parent / "_bundled" / name
    # Match the SDK's native/local-install fallbacks without starting it.
    home = Path.home()
    if os.name == "nt":
        yield home / ".local/bin/claude.exe"
    else:
        yield from (home / ".npm-global/bin/claude", Path("/usr/local/bin/claude"),
                    home / ".local/bin/claude", home / "node_modules/.bin/claude",
                    home / ".yarn/bin/claude", home / ".claude/local/claude")


def installed_agents() -> list[str]:
    """Registered agent names with an executable on PATH (or SDK Claude).

    This checks installation only. Credentials, CLI versions and optional
    protocol dependencies are still checked by the backend when it connects.
    """
    found = []
    for name in BACKENDS:
        present = bool(shutil.which(name))
        if name == "claude" and not present:
            present = any(p.is_file() and os.access(p, os.X_OK) for p in _claude_candidates())
        if present:
            found.append(name)
    return found
