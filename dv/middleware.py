"""中间件：插在「动词 → provider」之间的横切逻辑。

顺序固定：redact → approve → record → （retry 由 App 的循环执行）
中间件不改 provider、不改契约；任何一个中间件抛 VerbError 都会让本次调用失败并回执。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .errors import VerbError

# 参数名命中这些片段时按敏感处理（脱敏只影响记录，不影响真正传给 provider 的值）
_SENSITIVE_KEY = re.compile(r"(pass(word)?|secret|token|cookie|session|auth|卡号|cvv)", re.I)


@dataclass
class CallContext:
    verb: str
    args: dict[str, Any]
    provider: str | None = None
    receipt: dict[str, Any] = field(default_factory=dict)
    attempts: int = 0
    started_at: float = field(default_factory=time.perf_counter)
    # verified 是怎么来的：verify_state / upstream / not_attempted / verify_state_failed
    verify_source: str = ""

    @property
    def elapsed_ms(self) -> int:
        return int((time.perf_counter() - self.started_at) * 1000)


class Middleware:
    name = "middleware"

    def before(self, ctx: CallContext) -> None:  # noqa: B027 - 可选钩子
        ...

    def after(self, ctx: CallContext) -> None:  # noqa: B027 - 可选钩子
        ...


class RedactMiddleware(Middleware):
    """把敏感参数替换成 ***，只作用于记录，不改实际调用参数。"""

    name = "redact"

    def __init__(self, extra_keys: set[str] | None = None) -> None:
        self.extra_keys = extra_keys or set()

    def mask(self, args: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in args.items():
            if k in self.extra_keys or _SENSITIVE_KEY.search(k):
                out[k] = "***"
            elif isinstance(v, str) and len(v) > 200:
                out[k] = v[:200] + "…"
            else:
                out[k] = v
        return out


class ApproveMiddleware(Middleware):
    """危险动词前置审批。``approver(verb, args) -> bool`` 返回 False 即拒绝。"""

    name = "approve"

    def __init__(self, approver: Callable[[str, dict[str, Any]], bool], verbs: set[str] | None = None) -> None:
        self.approver = approver
        self.verbs = verbs or {
            "click", "click_at", "double_click", "right_click", "type", "set_value",
            "press", "drag", "page_click", "page_type", "page_upload", "page_navigate",
        }

    def before(self, ctx: CallContext) -> None:
        if ctx.verb in self.verbs and not self.approver(ctx.verb, ctx.args):
            raise VerbError("denied", f"{ctx.verb} 未通过审批", verb=ctx.verb)


class RecordMiddleware(Middleware):
    """记录每一次调用：动词、脱敏参数、provider、耗时、回执摘要。"""

    name = "record"

    def __init__(self, redact: RedactMiddleware | None = None, max_entries: int = 500) -> None:
        self.redact = redact or RedactMiddleware()
        self.max_entries = max_entries
        self.entries: list[dict[str, Any]] = []

    def after(self, ctx: CallContext) -> None:
        entry = {
            "verb": ctx.verb,
            "args": self.redact.mask({k: v for k, v in ctx.args.items() if not k.startswith("_")}),
            "provider": ctx.provider,
            "attempts": ctx.attempts,
            "elapsed_ms": ctx.elapsed_ms,
            "ok": ctx.receipt.get("ok"),
            "verified": ctx.receipt.get("verified"),
            "error": (ctx.receipt.get("error") or {}).get("code"),
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        self.entries.append(entry)
        if len(self.entries) > self.max_entries:
            del self.entries[: len(self.entries) - self.max_entries]

    def dump(self) -> list[dict[str, Any]]:
        return list(self.entries)


class RetryPolicy:
    """重试策略（由 App 的循环执行，不是中间件钩子）。

    只对可重试的码重试，且默认只重试一次；重试前会作废该 provider 的 anchor。
    """

    def __init__(self, max_attempts: int = 2, on: set[str] | None = None) -> None:
        self.max_attempts = max(1, max_attempts)
        self.on = on or {"stale_ref", "needs_foreground"}

    def should_retry(self, code: str, attempts_done: int) -> bool:
        return code in self.on and attempts_done < self.max_attempts


def build_default_chain(
    approver: Callable[[str, dict[str, Any]], bool] | None = None,
    record: RecordMiddleware | None = None,
) -> tuple[list[Middleware], RecordMiddleware]:
    """默认链：redact → （可选）approve → record。"""
    redact = RedactMiddleware()
    recorder = record or RecordMiddleware(redact=redact)
    chain: list[Middleware] = [redact]
    if approver is not None:
        chain.append(ApproveMiddleware(approver))
    chain.append(recorder)
    return chain, recorder
