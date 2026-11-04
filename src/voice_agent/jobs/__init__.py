"""Asynchronous coding jobs, independent of the voice connection."""

from .manager import JobManager
from .discovery import installed_agents

__all__ = ["JobManager", "installed_agents"]
