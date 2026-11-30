"""desktop-verbs：稳定动词契约 + 可插拔 provider。"""
from __future__ import annotations

from .app import App
from .errors import ERROR_CODES, VerbError, map_upstream
from .provider import Provider, ProviderResult
from .receipt import Receipt
from .ref import AnchorStore, ElementRecord, normalize_name
from .registry import Registry, load_registry

__version__ = "0.1.0"

__all__ = [
    "App",
    "AnchorStore",
    "ElementRecord",
    "ERROR_CODES",
    "Provider",
    "ProviderResult",
    "Receipt",
    "Registry",
    "VerbError",
    "load_registry",
    "map_upstream",
    "normalize_name",
    "__version__",
]
