"""网关域动词与审计实现（v0.7 交接指导表）。

涵盖：
- 身份组（对所有有效 key 可见）：whoami / gateway_status
- 管理组（仅对 managers 名册内 caller 可见）：keys_list / keys_create / keys_revoke / keys_rotate
- gateway 请求侧审计（fail-closed，与 broker 审计通过 request_id 关联）
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from . import auth as dvauth
from .broker_transport import BrokerError
from .receipt import CONTRACT_VERSION

IDENTITY_VERBS: frozenset[str] = frozenset({"whoami", "gateway_status"})
MANAGEMENT_VERBS: frozenset[str] = frozenset({"keys_list", "keys_create", "keys_revoke", "keys_rotate", "keys_set_scopes"})
MANAGEMENT_WRITE_VERBS: frozenset[str] = frozenset({"keys_create", "keys_revoke", "keys_rotate", "keys_set_scopes"})
GATEWAY_VERBS: frozenset[str] = IDENTITY_VERBS | MANAGEMENT_VERBS

DEFAULT_CALLER_TIMEOUT_S = 180
MIN_CALLER_TIMEOUT_S = 40

IDENTITY_VERB_SPECS: list[dict[str, Any]] = [
    {
        "verb": "whoami",
        "group": "gateway",
        "summary": "返回当前 API key 对应的 caller、scopes、full_access 与名册身份",
        "params": [],
        "scope": dvauth.SCOPE_GUI,
    },
    {
        "verb": "gateway_status",
        "group": "gateway",
        "summary": "返回网关认证、key 库统计与 broker 通道状态",
        "params": [],
        "scope": dvauth.SCOPE_GUI,
    },
]

MANAGEMENT_VERB_SPECS: list[dict[str, Any]] = [
    {
        "verb": "keys_list",
        "group": "gateway_admin",
        "summary": "列出脱敏后的 API key 记录与管理名册（含 pending 推导状态）",
        "params": ["caller"],
        "scope": "manager",
    },
    {
        "verb": "keys_create",
        "group": "gateway_admin",
        "summary": "经受保护 broker 与安全桌面确认为 target_caller 签发新 key",
        "params": ["target_caller", "scopes", "note", "dialog_deadline_s", "caller_timeout_s"],
        "scope": "manager",
    },
    {
        "verb": "keys_revoke",
        "group": "gateway_admin",
        "summary": "经受保护 broker 与安全桌面确认吊销 key（支持 key_id / target_caller）",
        "params": ["key_id", "target_caller", "dialog_deadline_s", "caller_timeout_s"],
        "scope": "manager",
    },
    {
        "verb": "keys_rotate",
        "group": "gateway_admin",
        "summary": "经受保护 broker 与安全桌面确认轮换 caller 的唯一活 key（继承满权标记）",
        "params": ["target_caller", "scopes", "note", "dialog_deadline_s", "caller_timeout_s"],
        "scope": "manager",
    },
    {
        "verb": "keys_set_scopes",
        "group": "gateway_admin",
        "summary": "经受保护 broker 与安全桌面确认在位修改指定 key_id 的执行类 scopes",
        "params": ["key_id", "scopes", "expected_scopes", "dialog_deadline_s", "caller_timeout_s"],
        "scope": "manager",
    },
]

_ALLOWED_FIELDS: dict[str, frozenset[str]] = {
    "whoami": frozenset(),
    "gateway_status": frozenset(),
    "keys_list": frozenset({"caller", "target_caller"}),
    "keys_create": frozenset({"caller", "target_caller", "scopes", "note", "dialog_deadline_s", "caller_timeout_s"}),
    "keys_revoke": frozenset({"key_id", "caller", "target_caller", "dialog_deadline_s", "caller_timeout_s"}),
    "keys_rotate": frozenset({"caller", "target_caller", "scopes", "note", "dialog_deadline_s", "caller_timeout_s"}),
    "keys_set_scopes": frozenset({"key_id", "scopes", "expected_scopes", "dialog_deadline_s", "caller_timeout_s"}),
}


class GatewayAuditWriter:
    """gateway 请求侧审计（fail-closed 预检 + JSONL 落盘）。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def check_writable(self) -> tuple[bool, str]:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._lock:
                with self.path.open("a", encoding="utf-8"):
                    pass
            return True, ""
        except OSError as exc:
            return False, str(exc)

    def write(self, record: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
        with self._lock:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()


def make_receipt(
    *,
    verb: str,
    ok: bool,
    checks: list[dict[str, Any]],
    observed: dict[str, Any] | None = None,
    result: dict[str, Any] | None = None,
    error: dict[str, Any] | None = None,
    request_id: str = "",
    duration_ms: int = 0,
    provider: str = "gateway",
) -> dict[str, Any]:
    verified = bool(ok) and bool(checks) and all(bool(c.get("pass")) for c in checks)
    out: dict[str, Any] = {
        "ok": ok,
        "verb": verb,
        "provider": provider,
        "verified": verified,
        "checks": checks,
        "observed": observed if observed is not None else {},
        "result": result if result is not None else {},
        "contract_version": CONTRACT_VERSION,
        "duration_ms": duration_ms,
    }
    if request_id:
        out["request_id"] = request_id
    if not ok and error is not None:
        out["error"] = error
    return out


def synthesize_client_timeout_receipt(verb: str, timeout_s: float) -> dict[str, Any]:
    """S-m：调用方先超时时由 dv 客户端在本侧合成回执（status=unknown, error=timeout）。"""
    return make_receipt(
        verb=verb,
        ok=False,
        checks=[],
        observed={"client_timeout_s": timeout_s},
        result={"status": "unknown"},
        error={
            "code": "timeout",
            "message": f"调用方超时（{timeout_s:g}s），key 库状态未知，请先调用 keys_list 回读",
        },
        provider="dv-client",
    )


def _error_response(
    verb: str,
    code: str,
    message: str,
    *,
    status: str = "not-executed",
    request_id: str = "",
    duration_ms: int = 0,
    checks: list[dict[str, Any]] | None = None,
    observed: dict[str, Any] | None = None,
    extra_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    res = {"status": status}
    if extra_result:
        res.update(extra_result)
    return make_receipt(
        verb=verb,
        ok=False,
        checks=checks or [],
        observed=observed or {},
        result=res,
        error={"code": code, "message": message},
        request_id=request_id,
        duration_ms=duration_ms,
    )


def _parse_scopes_arg(raw: Any) -> list[str]:
    if isinstance(raw, str):
        items = [s.strip() for s in raw.split(",") if s.strip()]
    elif isinstance(raw, list):
        items = [str(s).strip() for s in raw if str(s).strip()]
    else:
        raise ValueError("scopes 必须是字符串数组或逗号分隔字符串")
    return sorted(dvauth.normalize_execution_scopes(items))


def _check_undefined_fields(verb: str, args: dict[str, Any]) -> str | None:
    allowed = _ALLOWED_FIELDS.get(verb, frozenset())
    extra = sorted(k for k in args.keys() if k not in allowed)
    if extra:
        return f"存在未定义字段 {extra}（F2 严格拒绝）"
    return None


def dispatch_gateway_verb(
    verb: str,
    args: dict[str, Any],
    agent: dvauth.Agent,
    *,
    store: dvauth.KeyStore,
    broker: Any,
    audit: GatewayAuditWriter,
    elevation_health_fn: Callable[[], dict[str, Any]] | None = None,
    request_id: str | None = None,
    reload_timeout_s: float = 5.0,
    allow_console_session: bool = False,
    plaintext_out: list[str] | None = None,
) -> dict[str, Any]:
    """按 §1 九步顺序执行网关域动词。"""
    t0 = time.perf_counter()
    rid = request_id or ("req_" + uuid.uuid4().hex)

    def _ms() -> int:
        return int((time.perf_counter() - t0) * 1000)

    # ── 身份组（所有有效 key 可见）────────────────────────────────────
    if verb == "whoami":
        bad = _check_undefined_fields(verb, args)
        if bad:
            return _error_response(verb, "invalid_args", bad, request_id=rid, duration_ms=_ms())
        is_mgr = store.is_manager(agent.caller)
        data = {
            "caller": agent.caller,
            "key_id": agent.key_id,
            "scopes": sorted(agent.scopes),
            "full_access": agent.full_access,
            "effective_scopes": agent.effective_scopes(),
            "is_manager": is_mgr,
        }
        return make_receipt(
            verb=verb,
            ok=True,
            checks=[{"kind": "identity", "expected": "caller resolved", "actual": agent.caller, "pass": True}],
            observed=data,
            result={"status": "success", **data},
            request_id=rid,
            duration_ms=_ms(),
        )

    if verb == "gateway_status":
        bad = _check_undefined_fields(verb, args)
        if bad:
            return _error_response(verb, "invalid_args", bad, request_id=rid, duration_ms=_ms())
        elev = elevation_health_fn() if elevation_health_fn else (broker.health() if broker else {"ok": False})
        stats = store.stats()
        return make_receipt(
            verb=verb,
            ok=True,
            checks=[{"kind": "presence", "expected": "gateway status read", "actual": "ok", "pass": True}],
            observed={"auth": stats, "broker": elev},
            result={"status": "success", "auth": stats, "broker": elev},
            request_id=rid,
            duration_ms=_ms(),
        )

    # ── 管理组：第 2 步 名册判定 ──────────────────────────────────────
    if not (allow_console_session and agent.caller == dvauth.RESERVED_CALLER_EXACT) and not store.is_manager(agent.caller):
        return _error_response(
            verb,
            "denied",
            f"caller {agent.caller!r} 不在管理名册内",
            request_id=rid,
            duration_ms=_ms(),
        )

    # ── 第 3 步：请求字段纪律（F2）────────────────────────────────────
    bad = _check_undefined_fields(verb, args)
    if bad:
        return _error_response(verb, "invalid_args", bad, request_id=rid, duration_ms=_ms())

    # ── keys_list（只读管理动词，不走 broker）──────────────────────────
    if verb == "keys_list":
        filter_caller = str(args.get("target_caller") or args.get("caller") or "").strip()
        store.maybe_reload()
        keys = store.agents()
        if filter_caller:
            keys = [k for k in keys if k.get("caller") == filter_caller]
        return make_receipt(
            verb=verb,
            ok=True,
            checks=[{"kind": "presence", "expected": "keys listed", "actual": len(keys), "pass": True}],
            observed={"count": len(keys)},
            result={"status": "success", "keys": keys, "managers": store.managers()},
            request_id=rid,
            duration_ms=_ms(),
        )

    # ── 第 4 步：管理写操作参数校验 ───────────────────────────────────
    caller_timeout_raw = args.get("caller_timeout_s")
    caller_timeout_s = DEFAULT_CALLER_TIMEOUT_S
    if caller_timeout_raw is not None:
        try:
            caller_timeout_s = int(caller_timeout_raw)
        except (TypeError, ValueError):
            return _error_response(verb, "invalid_args", "caller_timeout_s 必须是整数", request_id=rid, duration_ms=_ms())
        if caller_timeout_s < MIN_CALLER_TIMEOUT_S:
            return _error_response(
                verb,
                "invalid_args",
                f"caller_timeout_s={caller_timeout_s} 小于 {MIN_CALLER_TIMEOUT_S} 秒，放不下最短确认对话框",
                request_id=rid,
                duration_ms=_ms(),
            )

    dialog_deadline_s: int | None = None
    if args.get("dialog_deadline_s") is not None:
        try:
            dialog_deadline_s = int(args["dialog_deadline_s"])
        except (TypeError, ValueError):
            return _error_response(verb, "invalid_args", "dialog_deadline_s 必须是整数", request_id=rid, duration_ms=_ms())

    store.maybe_reload()
    target_caller = str(args.get("target_caller") or args.get("caller") or "").strip()
    key_id = str(args.get("key_id") or "").strip()

    if verb in {"keys_create", "keys_rotate"}:
        if not target_caller:
            return _error_response(verb, "invalid_args", "缺少 target_caller（或 caller）", request_id=rid, duration_ms=_ms())
        if verb == "keys_create" and dvauth.is_reserved_caller(target_caller):
            return _error_response(
                verb,
                "invalid_args",
                f"target_caller {target_caller!r} 为保留名（console / console:* 不允许用作 key 的 caller）",
                request_id=rid,
                duration_ms=_ms(),
            )
        if "scopes" not in args:
            return _error_response(verb, "invalid_args", "缺少 scopes", request_id=rid, duration_ms=_ms())
        try:
            scopes = _parse_scopes_arg(args.get("scopes"))
        except ValueError as exc:
            return _error_response(verb, "invalid_args", str(exc), request_id=rid, duration_ms=_ms())
        op_name = "create" if verb == "keys_create" else "rotate"
        try:
            with store._lock:  # noqa: SLF001
                store.check_caller_invariant(target_caller, op=op_name, entries=store._entries)  # noqa: SLF001
        except dvauth.KeyStoreInvariantError as exc:
            return _error_response(verb, exc.code, exc.message, request_id=rid, duration_ms=_ms())

    elif verb == "keys_revoke":
        if not key_id and not target_caller:
            return _error_response(verb, "invalid_args", "keys_revoke 必须提供 key_id 或 target_caller", request_id=rid, duration_ms=_ms())
        with store._lock:  # noqa: SLF001
            entries = list(store._entries)  # noqa: SLF001
            if key_id and target_caller:
                rec = store.find_by_id(key_id, entries)
                if rec is not None and rec.get("caller") != target_caller:
                    return _error_response(
                        verb,
                        "invalid_args",
                        f"key_id={key_id} 的主人是 {rec.get('caller')!r}，与 target_caller={target_caller!r} 不一致（G1）",
                        request_id=rid,
                        duration_ms=_ms(),
                    )
            check_callers: set[str] = set()
            if target_caller:
                check_callers.add(target_caller)
            if key_id:
                rec = store.find_by_id(key_id, entries)
                if rec and rec.get("caller"):
                    check_callers.add(str(rec["caller"]))
            for tc in check_callers:
                try:
                    store.check_caller_invariant(tc, op="revoke", entries=entries)
                except dvauth.KeyStoreInvariantError as exc:
                    return _error_response(verb, exc.code, exc.message, request_id=rid, duration_ms=_ms())

    elif verb == "keys_set_scopes":
        if not key_id:
            return _error_response(verb, "invalid_args", "缺少 key_id", request_id=rid, duration_ms=_ms())
        if "scopes" not in args:
            return _error_response(verb, "invalid_args", "缺少 scopes", request_id=rid, duration_ms=_ms())
        if "expected_scopes" not in args or not isinstance(args.get("expected_scopes"), list):
            return _error_response(verb, "invalid_args", "expected_scopes 必须是字符串数组", request_id=rid, duration_ms=_ms())
        try:
            scopes = dvauth.parse_execution_scopes_strict(args.get("scopes"))
        except ValueError as exc:
            return _error_response(verb, "invalid_args", str(exc), request_id=rid, duration_ms=_ms())
        expected_scopes = [str(s).strip() for s in args.get("expected_scopes") if str(s).strip()]
        rec = store.key_by_id(key_id)
        if rec is None:
            return _error_response(verb, "invalid_args", f"未找到 key_id={key_id!r}", request_id=rid, duration_ms=_ms())
        if rec.get("revoked"):
            return _error_response(verb, "invalid_args", f"key_id={key_id!r} 已吊销，不可修改 scopes", request_id=rid, duration_ms=_ms())
        target_caller = str(rec.get("caller") or "")
        if len(store.get_active_keys(target_caller)) >= 3:
            return _error_response(
                verb,
                "internal_error",
                f"caller {target_caller!r} 存在多于两把活 key，状态与一人一钥不变量矛盾",
                request_id=rid,
                duration_ms=_ms(),
            )
        raw_before = [str(s).strip() for s in (rec.get("scopes") or []) if str(s).strip()]
        if set(raw_before) == set(scopes):
            return _error_response(verb, "invalid_args", "新旧 scopes 相同，无需修改", request_id=rid, duration_ms=_ms())
        if set(raw_before) != set(expected_scopes):
            return _error_response(
                verb,
                "stale_ref",
                f"key_id={key_id!r} 的 scopes 已变化，请重新读取后再发起",
                request_id=rid,
                duration_ms=_ms(),
            )

    # ── 第 5 步：审计预检（gateway 侧，fail-closed）──────────────────
    audit_ok, audit_err = audit.check_writable()
    if not audit_ok:
        return _error_response(
            verb,
            "provider_unavailable",
            f"gateway 审计不可写：{audit_err}",
            request_id=rid,
            duration_ms=_ms(),
        )

    # ── 第 6 步：递 broker（断管道不降级）──────────────────────────────
    if broker is None or not getattr(broker, "available", False):
        return _error_response(
            verb,
            "provider_unavailable",
            "broker 通道不可用（不降级为 gateway 自己执行）",
            request_id=rid,
            duration_ms=_ms(),
        )

    try:
        if verb == "keys_create":
            b_resp = broker.keys_create(
                caller=agent.caller,
                target_caller=target_caller,
                scopes=scopes,
                note=str(args.get("note") or ""),
                dialog_deadline_s=dialog_deadline_s,
                caller_timeout_s=caller_timeout_s,
                request_id=rid,
            )
        elif verb == "keys_revoke":
            b_resp = broker.keys_revoke(
                caller=agent.caller,
                key_id=key_id or None,
                target_caller=target_caller or None,
                dialog_deadline_s=dialog_deadline_s,
                caller_timeout_s=caller_timeout_s,
                request_id=rid,
            )
        elif verb == "keys_set_scopes":
            b_resp = broker.keys_set_scopes(
                caller=agent.caller,
                key_id=key_id,
                scopes=scopes,
                expected_scopes=expected_scopes,
                dialog_deadline_s=dialog_deadline_s,
                caller_timeout_s=caller_timeout_s,
                request_id=rid,
            )
        else:  # keys_rotate
            b_resp = broker.keys_rotate(
                caller=agent.caller,
                target_caller=target_caller,
                scopes=scopes,
                note=str(args.get("note") or "rotated"),
                dialog_deadline_s=dialog_deadline_s,
                caller_timeout_s=caller_timeout_s,
                request_id=rid,
            )
    except BrokerError as exc:
        if exc.reason == "busy":
            code, status = "busy", "not-executed"
        elif exc.reason == "timeout":
            code, status = "timeout", "unknown"
        else:
            code, status = "provider_unavailable", "not-executed"
        try:
            audit.write({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "request_id": rid,
                "caller": agent.caller,
                "verb": verb,
                "target_caller": target_caller,
                "key_id": key_id,
                "ok": False,
                "status": status,
                "error": code,
            })
        except Exception as audit_exc:  # noqa: BLE001 - S1: 审计落盘失败不冒 500
            return _error_response(
                verb,
                code,
                exc.message,
                status=status,
                request_id=rid,
                duration_ms=_ms(),
                observed={"gateway_audit_error": str(audit_exc)},
            )
        return _error_response(verb, code, exc.message, status=status, request_id=rid, duration_ms=_ms())
    except Exception as exc:  # noqa: BLE001 - S2: 非 BrokerError 异常兜底为 internal_error + unknown
        obs_err: dict[str, Any] = {}
        try:
            audit.write({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "request_id": rid,
                "caller": agent.caller,
                "verb": verb,
                "target_caller": target_caller,
                "key_id": key_id,
                "ok": False,
                "status": "unknown",
                "error": "internal_error",
            })
        except Exception as audit_exc:  # noqa: BLE001
            obs_err["gateway_audit_error"] = str(audit_exc)
        return _error_response(
            verb,
            "internal_error",
            f"broker 调用异常: {exc}",
            status="unknown",
            request_id=rid,
            duration_ms=_ms(),
            observed=obs_err,
        )

    # ── 第 8 步：回执组装（回执本体仍永不含明文，S-s 单独交出）──────────
    b_ok = bool(b_resp.get("ok"))
    b_result = dict(b_resp.get("result") or {})
    extracted_pt = b_result.get("plaintext")
    if (
        plaintext_out is not None
        and b_ok
        and b_result.get("status") == "success"
        and verb in {"keys_create", "keys_rotate"}
        and isinstance(extracted_pt, str)
        and extracted_pt
    ):
        plaintext_out.append(extracted_pt)
    # 无条件剥离：保证通用回执、幂等缓存与任何日志默认绝对干净
    for secret_k in ("key", "plaintext", "api_key"):
        b_result.pop(secret_k, None)
    b_checks = list(b_resp.get("checks") or [])
    b_error = b_resp.get("error") if not b_ok else None

    observed: dict[str, Any] = {"gateway_reloaded": False}

    # ── 第 9 步：写操作成功后立即重读 key 库 ──────────────────────────
    if b_result.get("status") == "success":
        reloaded = store.reload()
        observed["gateway_reloaded"] = True
        observed["reload_changed"] = reloaded

        if verb == "keys_revoke":
            revoked_ids = list(b_result.get("revoked_key_ids") or [])
            deadline = time.monotonic() + reload_timeout_s
            confirmed = False
            while True:
                store.reload()
                with store._lock:  # noqa: SLF001
                    all_revoked = all(
                        bool((store.find_by_id(kid, store._entries) or {}).get("revoked"))  # noqa: SLF001
                        for kid in revoked_ids
                    ) if revoked_ids else True
                if all_revoked:
                    confirmed = True
                    break
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)

            observed["revoke_reload_confirmed"] = confirmed
            if not confirmed:
                b_checks = [
                    c for c in b_checks if c.get("kind") != "reload"
                ] + [
                    {
                        "kind": "reload",
                        "expected": "old key rejected",
                        "actual": f"not yet rejected after {reload_timeout_s:g}s",
                        "pass": False,
                    }
                ]
            elif not any(c.get("kind") == "reload" for c in b_checks):
                b_checks.append({
                    "kind": "reload",
                    "expected": "old key rejected",
                    "actual": "rejected",
                    "pass": True,
                })

        elif verb == "keys_set_scopes":
            new_scopes_set = {str(s).strip() for s in (b_result.get("scopes_after") or []) if str(s).strip()}
            target_kid = str(b_result.get("key_id") or key_id)
            deadline = time.monotonic() + reload_timeout_s
            confirmed = False
            while True:
                store.reload()
                cur_rec = store.key_by_id(target_kid)
                if cur_rec is not None and not cur_rec.get("revoked") and set(cur_rec.get("scopes") or []) == new_scopes_set:
                    confirmed = True
                    break
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)

            observed["set_scopes_reload_confirmed"] = confirmed
            reload_item = {
                "kind": "reload",
                "expected": "new scopes enforced",
                "actual": "enforced" if confirmed else f"not yet enforced after {reload_timeout_s:g}s",
                "pass": confirmed,
            }
            # R4：保证 readback -> scopes:<key_id> -> reload 顺序
            non_reload = [c for c in b_checks if c.get("kind") != "reload"]
            receipt_items = [c for c in non_reload if c.get("kind") == "receipt"]
            core_items = [c for c in non_reload if c.get("kind") != "receipt"]
            b_checks = core_items + [reload_item] + receipt_items

    try:
        audit.write({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "request_id": rid,
            "caller": agent.caller,
            "verb": verb,
            "target_caller": target_caller,
            "key_id": b_result.get("key_id") or key_id,
            "ok": b_ok,
            "status": b_result.get("status"),
            "error": (b_error or {}).get("code") if isinstance(b_error, dict) else None,
        })
    except Exception as audit_exc:  # noqa: BLE001 - S1: broker 已执行，写审计异常不冒 500
        observed["gateway_audit_error"] = str(audit_exc)

    return make_receipt(
        verb=verb,
        ok=b_ok,
        checks=b_checks,
        observed=observed,
        result=b_result,
        error=b_error,
        request_id=rid,
        duration_ms=_ms(),
    )


def dispatch_gateway_verb_with_plaintext(
    verb: str,
    args: dict[str, Any],
    agent: dvauth.Agent,
    *,
    store: dvauth.KeyStore,
    broker: Any,
    audit: GatewayAuditWriter,
    elevation_health_fn: Callable[[], dict[str, Any]] | None = None,
    request_id: str | None = None,
    reload_timeout_s: float = 5.0,
    allow_console_session: bool = False,
) -> tuple[dict[str, Any], str | None]:
    """S-s：回执本体无明文，明文单独作为第二个返回值交出，仅供 /console/action 的 console 会话分支拼回响应。"""
    pt_box: list[str] = []
    receipt = dispatch_gateway_verb(
        verb,
        args,
        agent,
        store=store,
        broker=broker,
        audit=audit,
        elevation_health_fn=elevation_health_fn,
        request_id=request_id,
        reload_timeout_s=reload_timeout_s,
        allow_console_session=allow_console_session,
        plaintext_out=pt_box,
    )
    return receipt, (pt_box[0] if pt_box else None)
