"""链式排队：一次请求提交一串步骤，整链持桌面写锁（ADR-002 §1）。

解决两个问题
------------
1. **被插队**：A 的 snapshot 和 click 之间，前台被 B 换掉。
   整链持 ``App._write_lock``，其他 caller 的写操作在链结束前进不来；
   读动词不占锁，照常并行。
2. **失败留下中间态**：drag 停在 hold、修饰键按着没抬。
   收尾步骤由框架保证执行，不依赖调用方记得发。

收尾规则
--------
- ``cleanup`` 显式给：按给定顺序执行（如 ``key_up`` / ``mouse_up``）。
- 自动推导：链里成功执行的 ``key_down`` 若没有配对的 ``key_up``，自动补一条。
- 失败后**先**执行收尾，再返回结果；收尾自身的回执也带回，便于排查。

限制（ADR 待定项按此落地）
--------------------------
- 单链最多 ``MAX_STEPS`` 步、``MAX_SECONDS`` 秒，超了直接拒/中止。
- 步骤之间可以引用上一步结果：``{{steps.0.observed.ref}}`` 这样的占位符会在
  执行前替换（只在字符串值里替换；拿不到就报 invalid_args，不猜）。
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from typing import Any, Iterable

MAX_STEPS = 50
MAX_SECONDS = 600.0

_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z0-9_.\[\]]+)\s*\}\}")


class ChainError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


def _lookup(context: dict[str, Any], path: str) -> Any:
    """按点路径取值，支持 ``steps.0.receipt.observed.ref`` 与 ``args.x``。"""
    cur: Any = context
    for part in path.split("."):
        if isinstance(cur, dict):
            if part not in cur:
                raise KeyError(path)
            cur = cur[part]
        elif isinstance(cur, (list, tuple)):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                raise KeyError(path) from None
        else:
            raise KeyError(path)
    return cur


def resolve(value: Any, context: dict[str, Any]) -> Any:
    """递归替换字符串里的 ``{{path}}`` 占位符。"""
    if isinstance(value, str):
        whole = _PLACEHOLDER.fullmatch(value.strip())
        if whole:  # 整值就是占位符 → 保留原类型（数字/布尔/对象）
            return _lookup(context, whole.group(1))
        def _sub(match: re.Match[str]) -> str:
            found = _lookup(context, match.group(1))
            return found if isinstance(found, str) else json.dumps(found, ensure_ascii=False, default=str)
        return _PLACEHOLDER.sub(_sub, value)
    if isinstance(value, dict):
        return {k: resolve(v, context) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve(v, context) for v in value]
    return value


def _summarize(receipt: dict[str, Any]) -> dict[str, Any]:
    """步骤回执瘦身：保留判断需要的字段，避免整链回执被 snapshot 撑爆。"""
    keep = ("ok", "verified", "verb", "provider", "ref", "error", "elapsed_ms", "duration_ms")
    out = {k: receipt.get(k) for k in keep if k in receipt}
    observed = receipt.get("observed")
    if isinstance(observed, dict):
        out["observed_keys"] = sorted(observed.keys())[:20]
    return out


class ChainRunner:
    """执行一条链。线程安全：同一时刻只有一条链能拿到桌面写锁。"""

    def __init__(self, app: Any, events: Any | None = None, max_steps: int = MAX_STEPS,
                 max_seconds: float = MAX_SECONDS) -> None:
        self.app = app
        self.events = events
        self.max_steps = max_steps
        self.max_seconds = max_seconds

    # ---- 收尾推导 ----
    @staticmethod
    def derive_cleanup(steps: Iterable[dict[str, Any]], executed: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """key_down 没配 key_up → 补 key_up。返回按执行顺序的收尾步骤。"""
        downs: list[dict[str, Any]] = []
        for idx, step in enumerate(steps):
            if idx < len(executed) and executed[idx].get('ok') and str(step.get("verb")) == "key_down":
                downs.append({"index": idx, "args": step.get("args") or {}})
        ups: set[str] = set()
        for idx, step in enumerate(steps):
            if idx < len(executed) and executed[idx].get('ok') and str(step.get("verb")) == "key_up":
                combo = (step.get("args") or {}).get("combo") or (step.get("args") or {}).get("key")
                if combo:
                    ups.add(str(combo))
        cleanup: list[dict[str, Any]] = []
        for down in reversed(downs):
            combo = down["args"].get("combo") or down["args"].get("key")
            if not combo or str(combo) in ups:
                continue
            cleanup.append({"verb": "key_up", "args": {"combo": combo}, "_auto": True})
        return cleanup

    # ---- 执行 ----
    def run(
        self,
        steps: list[dict[str, Any]],
        *,
        caller: str,
        cleanup: list[dict[str, Any]] | None = None,
        stop_on_error: bool = True,
        cancel: Any = None,
        on_running: Any = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        if not steps:
            raise ChainError("invalid_args", "steps 不能为空")
        if len(steps) > self.max_steps:
            raise ChainError("invalid_args", f"单链最多 {self.max_steps} 步（给了 {len(steps)}）")
        for i, step in enumerate(steps):
            if not isinstance(step, dict) or not step.get("verb"):
                raise ChainError("invalid_args", f"第 {i} 步缺少 verb")
            if not isinstance(step.get("args") or {}, dict):
                raise ChainError("invalid_args", f"第 {i} 步 args 必须是对象")

        chain_id = 'chain_' + uuid.uuid4().hex
        self._publish("chain.start", {"chain_id": chain_id, "steps": len(steps)}, caller)

        context: dict[str, Any] = {"steps": [], "chain": {"id": chain_id, "caller": caller}}
        results: list[dict[str, Any]] = []
        failed_at: int | None = None
        aborted_reason = ""

        # 整链持桌面写锁（App 的锁在 gateway 启动时换成了 RLock）
        lock = getattr(self.app, "_write_lock", None)
        from .scheduler import DesktopQueue
        acquired = (lock.acquire(timeout=min(30.0, self.max_seconds), cancel=cancel)
                    if isinstance(lock, DesktopQueue) else
                    lock.acquire(timeout=self.max_seconds) if lock is not None else True)
        if not acquired:
            raise ChainError("timeout", "等不到桌面写锁（另一条链跑太久）")
        try:
            for idx, step in enumerate(steps):
                if idx == 0 and on_running and on_running() is False:
                    aborted_reason = 'cancelled before admission'
                    failed_at = 0
                    break
                if cancel is not None and cancel.is_set():
                    aborted_reason = 'caller disconnected or cancelled'
                    failed_at = idx
                    break
                if (time.perf_counter() - t0) > self.max_seconds:
                    aborted_reason = f"整链超过 {self.max_seconds:.0f}s 上限"
                    failed_at = idx
                    break
                verb = str(step["verb"])
                try:
                    args = resolve(step.get("args") or {}, context)
                except KeyError as exc:
                    results.append({"index": idx, "verb": verb, "ok": False,
                                    "error": {"code": "invalid_args", "message": f"占位符取不到值：{exc}"}})
                    failed_at = idx
                    break
                try:
                    args = {k: v for k, v in args.items() if k != 'caller' and not k.startswith('_')}
                    receipt = self.app.call(verb, caller=caller, **args)
                except Exception as exc:  # noqa: BLE001 - 失败也要走收尾
                    receipt = {"ok": False, "verified": False, "verb": verb,
                               "error": {"code": "internal_error", "message": str(exc)}}
                summary = _summarize(receipt)
                summary.update({"index": idx, "verb": verb})
                results.append(summary)
                context["steps"].append({"index": idx, "verb": verb, "receipt": receipt})
                self._publish("chain.step", {"chain_id": chain_id, "index": idx, "verb": verb,
                                             "ok": summary.get("ok")}, caller)
                if not receipt.get("ok", False):
                    failed_at = idx
                    if stop_on_error:
                        break
        finally:
            # ---- 收尾：框架保证，不依赖调用方 ----
            # 显式 cleanup 按给定顺序；自动推导的 key_up 已是最内层优先的顺序
            cleanup_steps = list(cleanup or []) + self.derive_cleanup(steps, results)
            cleanup_receipts: list[dict[str, Any]] = []
            for cstep in cleanup_steps:
                try:
                    cargs = {k: v for k, v in (cstep.get('args') or {}).items() if k != 'caller' and not k.startswith('_')}
                    creceipt = self.app.call(str(cstep["verb"]), caller=caller, **cargs)
                except Exception as exc:  # noqa: BLE001
                    creceipt = {"ok": False, "verified": False,
                                "error": {"code": "internal_error", "message": str(exc)}}
                cleanup_receipts.append({"verb": cstep.get("verb"), "auto": bool(cstep.get("_auto")),
                                         **_summarize(creceipt)})
            if lock is not None:
                lock.release()

        elapsed = int((time.perf_counter() - t0) * 1000)
        ok = failed_at is None and not aborted_reason
        receipt = {
            "ok": ok,
            "verb": "chain",
            "provider": "chain",
            "verified": ok,
            "chain_id": chain_id,
            "caller": caller,
            "steps_run": len(results),
            "steps_total": len(steps),
            "failed_at": failed_at,
            "steps": results,
            "cleanup": cleanup_receipts,
            "elapsed_ms": elapsed,
            "duration_ms": elapsed,
        }
        if aborted_reason:
            receipt["error"] = {"code": "timeout", "message": aborted_reason}
        elif failed_at is not None:
            receipt["error"] = {"code": "chain_failed", "message": f"第 {failed_at} 步失败"}
        self._publish("chain.done", {"chain_id": chain_id, "ok": ok, "failed_at": failed_at,
                                     "elapsed_ms": elapsed}, caller)
        return receipt

    def _publish(self, name: str, data: dict[str, Any], caller: str) -> None:
        if self.events is not None:
            try:
                self.events.publish(name, data, caller=caller)
            except Exception:  # noqa: BLE001 - 事件失败不影响执行
                pass
