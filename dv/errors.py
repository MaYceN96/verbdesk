"""错误码与上游映射。

对外只有这一组码；上游错误必须在 adapter 这一层映射掉，不允许直出。
见 ERRORS.md（本文件的表格与那份文档必须一致，测试会校验）。
"""
from __future__ import annotations

from typing import Any

# 对外错误码。顺序即文档顺序（14 码）。
ERROR_CODES: tuple[str, ...] = (
    "stale_ref",          # ref/句柄 定位不到目标了
    "ambiguous_ref",      # 同一 ref 命中多个元素，拒绝猜
    "not_visible",        # 存在但不可见（最小化/遮挡/offscreen）
    "needs_foreground",   # 目标状态不就绪（不在前台/锁屏/未出提示符）
    "denied",             # 策略拒绝（权限/审批/白名单）
    "timeout",            # 上游没在时限内完成（close/wait 超时），不等于「不支持」
    "invalid_args",       # 调用方少给了参数（缺 ref/combo/x,y/app…），不是能力问题
    "verify_failed",      # 动作已送达，但写后状态没对上（Electron 输入框典型）→ 绝不能重试
    "unsupported_action", # 当前 provider 无实现且无备选
    "provider_unavailable",  # 依赖的下游服务/进程不可用
    "busy",               # 对象被占用，稍后就行（带 retry_after）
    "limit_exceeded",     # 配额/上限到顶（带 detail.limit 与可选 retry_after）
    "cancelled",          # 被人或上层主动叫停（Stop / cancel / shell_kill）
    "internal_error",     # 服务本身未预期的内部故障（非下游不可用）
)

# 可自动重试的码（只这一次，且必须由 retry 中间件执行）
RETRYABLE: frozenset[str] = frozenset({"stale_ref", "needs_foreground", "provider_unavailable"})


class VerbError(Exception):
    """动词调用失败。`code` 一定是 ERROR_CODES 里的一个。"""

    def __init__(self, code: str, message: str = "", **extras: Any) -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"未知错误码 {code!r}，必须来自 ERROR_CODES")
        self.code = code
        self.message = message
        self.extras: dict[str, Any] = extras
        super().__init__(f"{code}: {message}" if message else code)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.extras:
            # 双发过渡期（v0 起，v1 停发 details）：detail 与 details 内容相同
            out["detail"] = self.extras
            out["details"] = self.extras
        return out


# 上游错误片段 → 我们的码。按顺序做「包含」匹配（小写比较）。
# 覆盖率由 tests/test_errors.py 对着 ERRORS.md 的表格校验。
_UPSTREAM_RULES: tuple[tuple[str, str], ...] = (
    ("stale_ref", "stale_ref"),
    ("no live element matches", "stale_ref"),
    ("token stale", "stale_ref"),
    ("snapshot_id_required", "stale_ref"),
    # 入口层给每个调用者独立会话：A 的 ref 拿到 B 的会话里，B 那边没有这份快照
    ("snapshot_not_found", "stale_ref"),
    ("snapshot '", "stale_ref"),
    # 动作**已经送达**，只是上游读回的状态没对上（Electron/Chromium 输入框最常见：
    # 文字进了 DOM，但 ValuePattern 读不到 → 上游报 post-action state 不匹配）。
    # 这不是 ref 过期，也**不能重试** —— 重试就是第二次输入。
    ("post-action state does not match", "verify_failed"),
    ("did not match the requested change", "verify_failed"),
    ("post_action_mismatch", "verify_failed"),
    ("ambiguous_target", "ambiguous_ref"),
    ("more than one window matches", "ambiguous_ref"),
    ("was not proven unique", "ambiguous_ref"),
    ("policy_denied", "denied"),
    ("permission denied", "denied"),
    ("consent_required", "denied"),
    ("browser_consent_required", "denied"),
    ("browser_requires_setup", "denied"),
    ("background_unavailable", "needs_foreground"),
    ("did not become foreground", "needs_foreground"),
    # adapter 自己的落点校验也用这个前缀（press 无 scope / headed 前台不一致）
    ("needs_foreground", "needs_foreground"),
    ("open and focus the operating system notification center", "needs_foreground"),
    ("notification center", "needs_foreground"),
    ("cannot accept focus", "needs_foreground"),
    ("requires --headed", "needs_foreground"),
    # 上游 TIMEOUT（实测 close-app 优雅关闭 5.06s 后回 {"code":"TIMEOUT",
    # "message":"Operation exceeded its deadline"}）。以前没有这条规则，落进
    # unsupported_action —— 调用方会以为「做不到」，其实只是没在时限内完成。
    ("exceeded its deadline", "timeout"),
    ("超时", "timeout"),
    ("invalid_args", "invalid_args"),
    ("action_not_supported", "unsupported_action"),
    ("setfocus is not available", "unsupported_action"),
    ("did not match within", "not_visible"),
    ("cannot capture a minimized window", "not_visible"),
    ("no matching window found", "stale_ref"),
    ("was not found with exact process identity", "stale_ref"),
    ("offscreen", "not_visible"),
    ("no on-screen window", "not_visible"),
    # 放在 not_visible 之后：wait 的「没等到」是 not_visible，别被通用 timeout 抢走
    ("timeout", "timeout"),
    ("timed out", "timeout"),
    ("harness unreachable", "provider_unavailable"),
    ("daemon transport error", "provider_unavailable"),
    ("daemon is incompatible", "provider_unavailable"),
    ("connection refused", "provider_unavailable"),
    ("daemon is not running", "provider_unavailable"),
    ("session has ended", "provider_unavailable"),
    ("session_not_started", "provider_unavailable"),
)


def map_upstream(raw: str | None, retryable: bool | None = None) -> tuple[str, bool]:
    """把上游错误文本映射成 (我们的码, 是否可重试)。

    未知错误不伪装成已知码：落到 unsupported_action，原文放进 extras。
    ACTION_FAILED 这类"可能是瞬时"的错误由 retryable 决定走向。
    """
    text = (raw or "").lower()
    for needle, code in _UPSTREAM_RULES:
        if needle in text:
            return code, code in RETRYABLE
    if "action_failed" in text:
        # 深树枚举失败多为瞬时；不可重试时才判为不可见
        return ("stale_ref", True) if retryable is not False else ("not_visible", False)
    return "unsupported_action", False
