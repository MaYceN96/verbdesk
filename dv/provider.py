"""provider 接口。

provider 只做三件事：报能力、报健康、执行一个动词。
它**不**管 ref（那是 adapter 的事）、不管错误码（映射在 adapter）、不管回执。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from .ref import ElementRecord


@dataclass
class ProviderResult:
    """provider 的原始返回，未经过映射。"""

    ok: bool = True
    data: dict[str, Any] = field(default_factory=dict)
    # snapshot / find 类动词：本次快照里的元素（adapter 会注册成 anchor）
    elements: list[ElementRecord] | None = None
    # 失败时的上游原文，交给 map_upstream 处理
    upstream_error: str | None = None
    # 上游自己声明的可重试性（None = 不知道）
    retryable: bool | None = None

    @classmethod
    def fail(cls, message: str, retryable: bool | None = None, **data: Any) -> "ProviderResult":
        return cls(ok=False, data=dict(data), upstream_error=message, retryable=retryable)


@runtime_checkable
class Provider(Protocol):
    name: str

    def capabilities(self) -> set[str]:
        """本 provider 声称支持的动词 id 集合。"""
        ...

    def health(self) -> dict[str, Any]:
        """健康与版本信息；不可用时抛 VerbError(provider_unavailable)。"""
        ...

    def call(self, verb: str, args: dict[str, Any]) -> ProviderResult:
        """执行一个动词。args 里的 ref 已由 adapter 解析成句柄（见 ref_fields）。"""
        ...

    def ref_fields(self) -> tuple[str, ...]:
        """哪些参数是 ref（adapter 负责替换成 provider 句柄）。"""
        ...
