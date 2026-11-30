"""FakeProvider：给单元测试用的脚本化 provider（不碰真实 UI）。

用法::

    fake = FakeProvider(capabilities={"snapshot", "click"})
    fake.script["snapshot"] = lambda args: ProviderResult(elements=[...])
    fake.script["click"] = ProviderResult.fail("ACTION_FAILED …")
"""
from __future__ import annotations

from typing import Any, Callable

from ..errors import VerbError
from ..provider import ProviderResult
from ..ref import ElementRecord


class FakeProvider:
    name = "fake"
    ref_fields_ = ("ref",)

    def __init__(self, name: str = "fake", capabilities: set[str] | None = None) -> None:
        self.name = name
        self._caps = capabilities or set()
        self.script: dict[str, Any] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.healthy = True

    # ---------- Provider 接口 ----------
    def capabilities(self) -> set[str]:
        return set(self._caps)

    def health(self) -> dict[str, Any]:
        if not self.healthy:
            raise VerbError("provider_unavailable", f"{self.name} 故意不可用")
        return {"ok": True, "provider": self.name}

    def call(self, verb: str, args: dict[str, Any]) -> ProviderResult:
        self.calls.append((verb, dict(args)))
        action = self.script.get(verb)
        if action is None:
            return ProviderResult.fail(f"ACTION_NOT_SUPPORTED: fake 没有 {verb} 的脚本")
        if callable(action):
            result = action(args)
        else:
            result = action
        if not isinstance(result, ProviderResult):
            raise TypeError(f"fake 脚本必须返回 ProviderResult，收到 {type(result)!r}")
        return result

    def ref_fields(self) -> tuple[str, ...]:
        return self.ref_fields_

    # ---------- 便捷构造 ----------
    def with_elements(self, verb: str, elements: list[ElementRecord]) -> "FakeProvider":
        self.script[verb] = ProviderResult(ok=True, elements=elements)
        return self

    def dispatch_ok(self, *verbs: str) -> "FakeProvider":
        for v in verbs:
            self.script[v] = ProviderResult(ok=True)
        return self

    def fail(self, verb: str, message: str, retryable: bool | None = None) -> "FakeProvider":
        self.script[verb] = ProviderResult.fail(message, retryable=retryable)
        return self
