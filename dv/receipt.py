"""回执：所有动作类动词的统一返回结构。

`verified` 是契约的核心：``ok=True`` 但 ``verified=False`` 视为**未完成**。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

# 契约版本号（T-049 / R-014）；后续升版只改这一行
CONTRACT_VERSION = "0"


@dataclass
class Receipt:
    verb: str
    provider: str
    ok: bool = True
    ref: str | None = None
    verified: bool = False
    checks: list[dict[str, Any]] = field(default_factory=list)
    observed: dict[str, Any] = field(default_factory=dict)
    result: dict[str, Any] = field(default_factory=dict)
    contract_version: str = CONTRACT_VERSION
    duration_ms: int = 0
    extras: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        # 铁律：verified = checks 非空且全 pass；checks 为空时 verified 恒为 False
        verified = bool(self.checks) and all(bool(c.get("pass")) for c in self.checks)
        out: dict[str, Any] = {
            "ok": self.ok,
            "verb": self.verb,
            "provider": self.provider,
            "verified": verified,
            "checks": self.checks,
            "observed": self.observed,
            "result": self.result,
            "contract_version": self.contract_version,
            "duration_ms": self.duration_ms,
        }
        if self.ref:
            out["ref"] = self.ref
        if self.extras:
            # 开放字段：供中间件与未来扩展，不承诺稳定
            out["extras"] = self.extras
        return out


class ReceiptBuilder:
    """带计时的回执构造器；用法：``with ReceiptBuilder(verb, provider) as rb: ...``"""

    def __init__(self, verb: str, provider: str) -> None:
        self.receipt = Receipt(verb=verb, provider=provider)
        self._t0 = time.perf_counter()

    def __enter__(self) -> Receipt:
        return self.receipt

    def __exit__(self, *exc: object) -> None:
        self.receipt.duration_ms = int((time.perf_counter() - self._t0) * 1000)


def error_receipt(
    verb: str,
    provider: str | None,
    error: dict[str, Any],
    duration_ms: int = 0,
    **extra: Any,
) -> dict[str, Any]:
    """失败也走回执结构，调用方不需要两套解析逻辑。"""
    out: dict[str, Any] = {
        "ok": False,
        "verb": verb,
        "provider": provider,
        "verified": False,
        "checks": [],
        "observed": {},
        "result": {},
        "contract_version": CONTRACT_VERSION,
        "duration_ms": duration_ms,
        "error": error,
    }
    if extra:
        out.update(extra)
    return out
