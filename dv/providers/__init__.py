"""provider 实现集合。"""
from __future__ import annotations

from .ad import AgentDesktopProvider
from .cua import CuaDriverProvider
from .fake import FakeProvider

__all__ = ["AgentDesktopProvider", "CuaDriverProvider", "FakeProvider"]
