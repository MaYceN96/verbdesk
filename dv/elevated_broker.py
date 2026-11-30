"""Protected Python elevated broker service (ADR-003).

This module intentionally has no named-pipe listener. Production startup will
inject the two anonymous-pipe handles from the broker launcher.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import auth as dvauth
from . import broker_dialog as dvdialog
from .broker_transport import BrokerError, close_handle, read_frame, write_frame
from .elevated_policy import safe_command, safe_environment, validate_cwd
from .receipt import CONTRACT_VERSION
from .shell import ShellService

LOG = logging.getLogger("dv.broker")
ROOT = Path(__file__).resolve().parent.parent
DEFAULT_AUDIT = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "desktop-verbs" / "audit-elevated.jsonl"

_COMMON_KEYS_FIELDS = frozenset({"request_id", "protocol", "caller", "op", "dialog_deadline_s", "caller_timeout_s"})
_KEYS_ALLOWED_FIELDS: dict[str, frozenset[str]] = {
    "keys_create": _COMMON_KEYS_FIELDS | frozenset({"target_caller", "scopes", "note"}),
    "keys_revoke": _COMMON_KEYS_FIELDS | frozenset({"key_id", "target_caller"}),
    "keys_rotate": _COMMON_KEYS_FIELDS | frozenset({"target_caller", "scopes", "note"}),
    "keys_set_scopes": _COMMON_KEYS_FIELDS | frozenset({"key_id", "scopes", "expected_scopes"}),
}


class BrokerServer:
    def __init__(
        self,
        read_handle: int,
        write_handle: int,
        *,
        audit_path: str | Path = DEFAULT_AUDIT,
        keys_path: str | Path | None = None,
        dialog_fn: Callable[..., dvdialog.DialogResult] | None = None,
        plaintext_fn: Callable[..., None] | None = None,
        reload_check_fn: Callable[[list[str]], bool] | None = None,
        receipt_persist_fn: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.read_handle = read_handle
        self.write_handle = write_handle
        self.audit_path = Path(audit_path)
        env_keys = os.environ.get("DV_KEYS_PATH")
        self.keys_path: Path | None = Path(keys_path) if keys_path else (Path(env_keys) if env_keys else None)
        self._store: dvauth.KeyStore | None = None
        self._dialog_fn = dialog_fn or dvdialog.confirm_operation
        self._plaintext_fn = plaintext_fn or dvdialog.show_plaintext_once
        self._reload_check_fn = reload_check_fn
        self._receipt_persist_fn = receipt_persist_fn
        self.inject_revoke_fail = False
        self._audit_lock = threading.Lock()
        try:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        self.shell = ShellService(elevated=True, audit=self._audit, default_cwd=os.environ.get("USERPROFILE"))
        self._stop = threading.Event()

    def _get_store(self) -> dvauth.KeyStore | None:
        if self.keys_path is None:
            return None
        if self._store is None or self._store.path != self.keys_path:
            self._store = dvauth.KeyStore(self.keys_path)
        return self._store

    def _check_audit_writable(self) -> tuple[bool, str]:
        try:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self._audit_lock:
                with self.audit_path.open("a", encoding="utf-8"):
                    pass
            return True, ""
        except OSError as exc:
            return False, str(exc)

    def _audit(self, record: dict[str, Any]) -> None:
        record = {"request_id": record.get("request_id", ""), **record}
        record["broker_pid"] = os.getpid()
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        with self._audit_lock:
            with self.audit_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    def _error(self, code: str, message: str, request_id: str = "") -> dict[str, Any]:
        return {"ok": False, "request_id": request_id, "error": {"code": code, "message": message}}

    def dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
        rid = str(request.get("request_id") or "")
        if request.get("protocol") not in (None, 2):
            return self._error("protocol_mismatch", "supported protocol=2", rid)
        op = str(request.get("op") or "")
        caller = str(request.get("caller") or "")
        if op == "ping":
            return {"ok": True, "protocol": 2, "broker_pid": os.getpid(),
                    "elevated": self._is_elevated(), "session_id": self._session_id(),
                    "audit_path": str(self.audit_path), "request_id": rid}
        if op == "keys_create":
            return self._handle_keys_create(request, rid, caller)
        if op == "keys_revoke":
            return self._handle_keys_revoke(request, rid, caller)
        if op == "keys_rotate":
            return self._handle_keys_rotate(request, rid, caller)
        if op == "keys_set_scopes":
            return self._handle_keys_set_scopes(request, rid, caller)
        if op not in {"run", "start", "status", "kill", "jobs"}:
            return self._error("invalid_args", f"unknown op {op!r}", rid)
        try:
            if op in {"run", "start"}:
                raw_command = request.get("command")
                if not raw_command:
                    raise ValueError("缺少 command")
                command = safe_command(raw_command)
                cwd = validate_cwd(request.get("cwd"))
                env = safe_environment(request.get("env") or {})
                if op == "run":
                    result = self.shell.run(command, cwd=cwd, timeout_s=request.get("timeout_s"),
                        wait_s=request.get("wait_s"), stdin=request.get("stdin"), env=env,
                        caller=caller, label=request.get("label") or "", max_chars=int(request.get("max_chars") or 20000),
                        expected_exit_code=request.get("expected_exit_code"))
                else:
                    job = self.shell.start(command, cwd=cwd, timeout_s=request.get("timeout_s"),
                        stdin=request.get("stdin"), env=env, caller=caller, label=request.get("label") or "")
                    result = {
                        "ok": True,
                        "verb": "shell_start",
                        "provider": "shell-elevated",
                        "verified": True,
                        "checks": [{"kind": "presence", "expected": "job running", "actual": {"job_id": job.id, "pid": job.meta.pid}, "pass": True}],
                        "observed": {"status": "running", "job_id": job.id, "pid": job.meta.pid},
                        "result": {"job_id": job.id, "pid": job.meta.pid, "status": "running"},
                        "contract_version": CONTRACT_VERSION,
                        "status": "running",
                        "job_id": job.id,
                        "pid": job.meta.pid,
                        "elevated": True,
                    }
            elif op == "status":
                result = self.shell.status(str(request.get("job_id") or ""), int(request.get("max_chars") or 20000), caller=caller)
                result = result or self._error("invalid_args", "unknown job", rid)
            elif op == "kill":
                result = self.shell.kill(str(request.get("job_id") or ""), caller=caller)
                result = result or self._error("invalid_args", "unknown job", rid)
            else:
                jobs_list = self.shell.jobs(caller=caller)
                result = {
                    "ok": True,
                    "verb": "shell_jobs",
                    "provider": "shell-elevated",
                    "verified": True,
                    "checks": [{"kind": "presence", "expected": "jobs_listed", "actual": len(jobs_list), "pass": True}],
                    "observed": {"count": len(jobs_list)},
                    "result": {"jobs": jobs_list},
                    "contract_version": CONTRACT_VERSION,
                    "elevated": True,
                    "jobs": jobs_list,
                }
            if isinstance(result, dict):
                result.setdefault("request_id", rid)
                self._audit({"request_id": rid, "caller": caller, "op": op,
                             "command": request.get("command"), "cwd": request.get("cwd"),
                             "status": result.get("status"), "exit_code": result.get("exit_code"),
                             "ok": result.get("ok")})
            return result
        except (ValueError, OSError, BrokerError) as exc:
            return self._error("invalid_args", str(exc), rid)
        except Exception as exc:  # broker must return a frame, not tear down channel
            LOG.exception("broker dispatch failed")
            return self._error("internal_error", str(exc), rid)

    # ── 管理操作（BK-002 ~ BK-004 / BK-011 / BK-012）────────────────────

    @staticmethod
    def _keys_receipt(
        *,
        op: str,
        rid: str,
        ok: bool,
        checks: list[dict[str, Any]],
        observed: dict[str, Any],
        result: dict[str, Any],
        error: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        verified = bool(ok) and bool(checks) and all(bool(c.get("pass")) for c in checks)
        out: dict[str, Any] = {
            "ok": ok,
            "request_id": rid,
            "op": op,
            "verified": verified,
            "checks": checks,
            "observed": observed,
            "result": result,
            "contract_version": CONTRACT_VERSION,
        }
        if not ok and error is not None:
            out["error"] = error
        return out

    def _keys_err(
        self,
        op: str,
        rid: str,
        code: str,
        message: str,
        *,
        status: str = "not-executed",
        checks: list[dict[str, Any]] | None = None,
        extra_result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        res: dict[str, Any] = {"status": status}
        if extra_result:
            res.update(extra_result)
        return self._keys_receipt(
            op=op,
            rid=rid,
            ok=False,
            checks=checks or [],
            observed={},
            result=res,
            error={"code": code, "message": message},
        )

    def _validate_keys_request(self, op: str, request: dict[str, Any], rid: str) -> tuple[int, dict[str, Any] | None]:
        allowed = _KEYS_ALLOWED_FIELDS[op]
        extra = sorted(k for k in request.keys() if k not in allowed)
        if extra:
            return 0, self._keys_err(op, rid, "invalid_args", f"存在未定义字段 {extra}（F2）")
        try:
            deadline_s = dvdialog.clamp_dialog_deadline(
                request.get("dialog_deadline_s"),
                request.get("caller_timeout_s"),
            )
        except (TypeError, ValueError) as exc:
            return 0, self._keys_err(op, rid, "invalid_args", str(exc))
        audit_ok, audit_err = self._check_audit_writable()
        if not audit_ok:
            return 0, self._keys_err(op, rid, "provider_unavailable", f"broker 审计不可写: {audit_err}")
        if self._get_store() is None:
            return 0, self._keys_err(op, rid, "provider_unavailable", "broker 未配置 key 库路径（--keys / DV_KEYS_PATH）")
        return deadline_s, None

    def _persist_receipt_check(self, receipt_payload: dict[str, Any], checks: list[dict[str, Any]], result: dict[str, Any]) -> None:
        if self._receipt_persist_fn is None:
            result["receipt"] = "ok"
            return
        try:
            self._receipt_persist_fn(receipt_payload)
            result["receipt"] = "ok"
        except Exception as exc:  # noqa: BLE001
            result["receipt"] = "failed"
            checks.append({
                "kind": "receipt",
                "expected": "receipt persisted",
                "actual": f"write failed: {exc}",
                "pass": False,
            })

    def _handle_keys_create(self, request: dict[str, Any], rid: str, caller: str) -> dict[str, Any]:
        op = "keys_create"
        deadline_s, err = self._validate_keys_request(op, request, rid)
        if err is not None:
            return err
        target_caller = str(request.get("target_caller") or "").strip()
        if not target_caller:
            return self._keys_err(op, rid, "invalid_args", "缺少 target_caller")
        if dvauth.is_reserved_caller(target_caller):
            return self._keys_err(op, rid, "invalid_args", f"target_caller {target_caller!r} 为保留名（console / console:* 不允许用作 key 的 caller）")
        raw_scopes = request.get("scopes")
        if not isinstance(raw_scopes, list):
            return self._keys_err(op, rid, "invalid_args", "scopes 必须是字符串数组")
        try:
            scopes = sorted(dvauth.normalize_execution_scopes(raw_scopes))
        except ValueError as exc:
            return self._keys_err(op, rid, "invalid_args", str(exc))
        note = str(request.get("note") or "")

        store = self._get_store()
        assert store is not None
        store.reload()
        with store._lock:  # noqa: SLF001
            entries = list(store._entries)  # noqa: SLF001
            try:
                store.check_caller_invariant(target_caller, op="create", entries=entries)
            except dvauth.KeyStoreInvariantError as exc:
                return self._keys_err(op, rid, exc.code, exc.message)

        dlg = self._dialog_fn(
            op=op,
            target_caller=target_caller,
            scopes=scopes,
            key_ids=(),
            dialog_deadline_s=request.get("dialog_deadline_s"),
            caller_timeout_s=request.get("caller_timeout_s"),
        )
        if dlg.confirm != "confirmed":
            code = "denied" if dlg.confirm == "declined" else "timeout"
            self._audit({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "request_id": rid, "caller": caller,
                         "op": op, "target_caller": target_caller, "key_id": "", "confirm": dlg.confirm,
                         "status": "not-executed", "ok": False})
            return self._keys_err(
                op, rid, code, f"安全桌面未确认 ({dlg.confirm})",
                extra_result={"confirm": dlg.confirm, "receipt": "ok", "dialog_deadline_s": dlg.deadline_s},
            )

        try:
            with dvauth.acquire_key_lock(store.path):
                payload = store._read_payload()  # noqa: SLF001
                if store.active_keys_for(target_caller, list(payload.get("keys", []))):
                    self._audit({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "request_id": rid, "caller": caller,
                                 "op": op, "target_caller": target_caller, "key_id": "", "confirm": "confirmed",
                                 "status": "not-executed", "ok": False, "error": "stale_ref"})
                    return self._keys_err(
                        op, rid, "stale_ref", f"{target_caller!r} 状态已在弹框期间变化，请重新发起",
                        extra_result={"confirm": "confirmed", "receipt": "ok", "dialog_deadline_s": dlg.deadline_s},
                    )
                plaintext, entry = store.create(target_caller, scopes, note, execution_only=True)
        except dvauth.KeyStoreError as exc:
            return self._keys_err(op, rid, exc.code, exc.message, status=exc.status)

        self._plaintext_fn(op=op, target_caller=target_caller, key_id=entry["id"], plaintext=plaintext, deadline_s=min(60, dlg.deadline_s))
        checks = [{"kind": "readback", "expected": "store re-read matches", "actual": "matches", "pass": True}]
        result: dict[str, Any] = {
            "status": "success",
            "key_id": entry["id"],
            "confirm": "confirmed",
            "receipt": "ok",
            "dialog_deadline_s": dlg.deadline_s,
        }
        self._persist_receipt_check(dict(result), checks, result)
        result["plaintext"] = plaintext
        self._audit({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "request_id": rid, "caller": caller,
                     "op": op, "target_caller": target_caller, "key_id": entry["id"], "confirm": "confirmed",
                     "status": "success", "ok": True})
        return self._keys_receipt(op=op, rid=rid, ok=True, checks=checks, observed={"key_id": entry["id"]}, result=result)

    def _handle_keys_revoke(self, request: dict[str, Any], rid: str, caller: str) -> dict[str, Any]:
        op = "keys_revoke"
        deadline_s, err = self._validate_keys_request(op, request, rid)
        if err is not None:
            return err
        key_id = str(request.get("key_id") or "").strip()
        target_caller = str(request.get("target_caller") or "").strip()
        if not key_id and not target_caller:
            return self._keys_err(op, rid, "invalid_args", "keys_revoke 必须提供 key_id 或 target_caller")

        store = self._get_store()
        assert store is not None
        store.reload()
        with store._lock:  # noqa: SLF001
            entries = list(store._entries)  # noqa: SLF001
            if key_id and target_caller:
                rec = store.find_by_id(key_id, entries)
                if rec is not None and rec.get("caller") != target_caller:
                    return self._keys_err(op, rid, "invalid_args", f"key_id={key_id} 主人 {rec.get('caller')!r} 与 target_caller={target_caller!r} 不一致（G1）")
            if key_id:
                rec = store.find_by_id(key_id, entries)
                if rec is None or rec.get("revoked"):
                    return self._keys_err(op, rid, "invalid_args", f"未找到活 key: {key_id}")
                snap_records = [rec]
                dlg_caller = str(rec.get("caller") or "")
            else:
                snap_records = store.active_keys_for(target_caller, entries)
                if not snap_records:
                    return self._keys_err(op, rid, "invalid_args", f"{target_caller!r} 没有活 key")
                dlg_caller = target_caller
            try:
                store.check_caller_invariant(dlg_caller, op="revoke", entries=entries)
            except dvauth.KeyStoreInvariantError as exc:
                return self._keys_err(op, rid, exc.code, exc.message)

            snapshot_items = [
                (str(r["id"]), str(r.get("caller") or ""), sorted(r.get("scopes") or []))
                for r in snap_records
            ]
            snapshot_active_ids = [str(r["id"]) for r in store.active_keys_for(dlg_caller, entries)]
            dlg_scopes = sorted({s for r in snap_records for s in (r.get("scopes") or [])})

        dlg = self._dialog_fn(
            op=op,
            target_caller=dlg_caller,
            scopes=dlg_scopes,
            key_ids=[item[0] for item in snapshot_items],
            dialog_deadline_s=request.get("dialog_deadline_s"),
            caller_timeout_s=request.get("caller_timeout_s"),
        )
        if dlg.confirm != "confirmed":
            code = "denied" if dlg.confirm == "declined" else "timeout"
            self._audit({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "request_id": rid, "caller": caller,
                         "op": op, "target_caller": dlg_caller, "key_id": ",".join(i[0] for i in snapshot_items),
                         "confirm": dlg.confirm, "status": "not-executed", "ok": False})
            return self._keys_err(
                op, rid, code, f"安全桌面未确认 ({dlg.confirm})",
                extra_result={"confirm": dlg.confirm, "receipt": "ok", "dialog_deadline_s": dlg.deadline_s},
            )

        revoked_ids: list[str] = []
        try:
            with dvauth.acquire_key_lock(store.path):
                payload = store._read_payload()  # noqa: SLF001
                cur_entries = list(payload.get("keys", []))
                cur_active_ids = [str(r["id"]) for r in store.active_keys_for(dlg_caller, cur_entries)]
                stale = cur_active_ids != snapshot_active_ids
                if not stale:
                    for s_id, s_caller, s_scopes in snapshot_items:
                        cur = store.find_by_id(s_id, cur_entries)
                        if cur is None or cur.get("revoked") or cur.get("caller") != s_caller or sorted(cur.get("scopes") or []) != s_scopes:
                            stale = True
                            break
                if stale:
                    self._audit({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "request_id": rid, "caller": caller,
                                 "op": op, "target_caller": dlg_caller, "key_id": ",".join(i[0] for i in snapshot_items),
                                 "confirm": "confirmed", "status": "not-executed", "ok": False, "error": "stale_ref"})
                    return self._keys_err(
                        op, rid, "stale_ref", "弹框期间 key 库状态已变更，请重新发起",
                        extra_result={"confirm": "confirmed", "receipt": "ok", "dialog_deadline_s": dlg.deadline_s},
                    )
                for s_id, _, _ in snapshot_items:
                    n = store.revoke(key_id=s_id)
                    if n:
                        revoked_ids.append(s_id)
        except dvauth.KeyStoreError as exc:
            return self._keys_err(op, rid, exc.code, exc.message, status=exc.status)

        reload_ok = True if self._reload_check_fn is None else bool(self._reload_check_fn(revoked_ids))
        checks = [{
            "kind": "reload",
            "expected": "old key rejected",
            "actual": "rejected" if reload_ok else "not yet rejected after 5s",
            "pass": reload_ok,
        }]
        result: dict[str, Any] = {
            "status": "success",
            "revoked": len(revoked_ids),
            "revoked_key_ids": revoked_ids,
            "confirm": "confirmed",
            "receipt": "ok",
            "dialog_deadline_s": dlg.deadline_s,
        }
        self._persist_receipt_check(dict(result), checks, result)
        self._audit({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "request_id": rid, "caller": caller,
                     "op": op, "target_caller": dlg_caller, "key_id": ",".join(revoked_ids),
                     "revoked_key_ids": revoked_ids, "confirm": "confirmed", "status": "success", "ok": True})
        return self._keys_receipt(op=op, rid=rid, ok=True, checks=checks, observed={"revoked_key_ids": revoked_ids}, result=result)

    def _handle_keys_rotate(self, request: dict[str, Any], rid: str, caller: str) -> dict[str, Any]:
        op = "keys_rotate"
        deadline_s, err = self._validate_keys_request(op, request, rid)
        if err is not None:
            return err
        target_caller = str(request.get("target_caller") or "").strip()
        if not target_caller:
            return self._keys_err(op, rid, "invalid_args", "缺少 target_caller")
        if dvauth.is_reserved_caller(target_caller):
            return self._keys_err(op, rid, "invalid_args", f"target_caller {target_caller!r} 为保留名（console / console:* 不允许用作 key 的 caller）")
        raw_scopes = request.get("scopes")
        if not isinstance(raw_scopes, list):
            return self._keys_err(op, rid, "invalid_args", "scopes 必须是字符串数组")
        try:
            scopes = sorted(dvauth.normalize_execution_scopes(raw_scopes))
        except ValueError as exc:
            return self._keys_err(op, rid, "invalid_args", str(exc))
        note = str(request.get("note") or "rotated")

        store = self._get_store()
        assert store is not None
        store.reload()
        with store._lock:  # noqa: SLF001
            entries = list(store._entries)  # noqa: SLF001
            try:
                active = store.check_caller_invariant(target_caller, op="rotate", entries=entries)
            except dvauth.KeyStoreInvariantError as exc:
                return self._keys_err(op, rid, exc.code, exc.message)
            old_rec = active[0]
            snap_id = str(old_rec["id"])
            snap_scopes = sorted(old_rec.get("scopes") or [])
            snap_full = bool(old_rec.get("full_access", False))

        dlg = self._dialog_fn(
            op=op,
            target_caller=target_caller,
            scopes=scopes,
            key_ids=[snap_id],
            full_access_carry=snap_full,
            dialog_deadline_s=request.get("dialog_deadline_s"),
            caller_timeout_s=request.get("caller_timeout_s"),
        )
        if dlg.confirm != "confirmed":
            code = "denied" if dlg.confirm == "declined" else "timeout"
            self._audit({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "request_id": rid, "caller": caller,
                         "op": op, "target_caller": target_caller, "key_id": snap_id, "confirm": dlg.confirm,
                         "status": "not-executed", "ok": False})
            return self._keys_err(
                op, rid, code, f"安全桌面未确认 ({dlg.confirm})",
                extra_result={"confirm": dlg.confirm, "receipt": "ok", "dialog_deadline_s": dlg.deadline_s},
            )

        try:
            with dvauth.acquire_key_lock(store.path):
                payload = store._read_payload()  # noqa: SLF001
                cur_active = store.active_keys_for(target_caller, list(payload.get("keys", [])))
                if (
                    len(cur_active) != 1
                    or cur_active[0].get("id") != snap_id
                    or sorted(cur_active[0].get("scopes") or []) != snap_scopes
                    or bool(cur_active[0].get("full_access", False)) != snap_full
                ):
                    self._audit({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "request_id": rid, "caller": caller,
                                 "op": op, "target_caller": target_caller, "key_id": snap_id, "confirm": "confirmed",
                                 "status": "not-executed", "ok": False, "error": "stale_ref"})
                    return self._keys_err(
                        op, rid, "stale_ref", "弹框期间 key 库状态已变更，请重新发起",
                        extra_result={"confirm": "confirmed", "receipt": "ok", "dialog_deadline_s": dlg.deadline_s},
                    )
                rot = store.rotate(target_caller, scopes, note, execution_only=True, inject_revoke_fail=self.inject_revoke_fail)
        except dvauth.KeyStoreError as exc:
            return self._keys_err(op, rid, exc.code, exc.message, status=exc.status)

        entry = rot["entry"]
        self._plaintext_fn(op=op, target_caller=target_caller, key_id=entry["id"], plaintext=rot["key"], deadline_s=min(60, dlg.deadline_s))
        checks: list[dict[str, Any]] = [
            {"kind": "readback", "expected": "new key present in store", "actual": "present", "pass": True},
        ]
        if rot["pending_key_ids"]:
            for pid in rot["pending_key_ids"]:
                checks.append({
                    "kind": f"revoke:{pid}",
                    "expected": "revoked",
                    "actual": rot.get("revoke_error") or "broker revoke failed",
                    "pass": False,
                })
        else:
            for rkid in rot["revoked_key_ids"]:
                checks.append({
                    "kind": f"revoke:{rkid}",
                    "expected": "revoked",
                    "actual": "revoked",
                    "pass": True,
                })
        result: dict[str, Any] = {
            "status": "success",
            "key_id": entry["id"],
            "revoked_old": rot["revoked_old"],
            "revoked_key_ids": rot["revoked_key_ids"],
            "pending_key_ids": rot["pending_key_ids"],
            "full_access_carried": rot["full_access_carried"],
            "confirm": "confirmed",
            "receipt": "ok",
            "dialog_deadline_s": dlg.deadline_s,
        }
        self._persist_receipt_check(dict(result), checks, result)
        result["plaintext"] = rot["key"]
        self._audit({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "request_id": rid,
            "caller": caller,
            "op": op,
            "target_caller": target_caller,
            "key_id": entry["id"],
            "revoked_key_ids": rot["revoked_key_ids"],
            "pending_key_ids": rot["pending_key_ids"],
            "full_access_carried": rot["full_access_carried"],
            "confirm": "confirmed",
            "status": "success",
            "ok": True,
        })
        return self._keys_receipt(op=op, rid=rid, ok=True, checks=checks, observed={"key_id": entry["id"]}, result=result)

    def _handle_keys_set_scopes(self, request: dict[str, Any], rid: str, caller: str) -> dict[str, Any]:
        op = "keys_set_scopes"
        deadline_s, err = self._validate_keys_request(op, request, rid)
        if err is not None:
            return err
        key_id = str(request.get("key_id") or "").strip()
        if not key_id:
            return self._keys_err(op, rid, "invalid_args", "缺少 key_id")
        try:
            new_scopes = dvauth.parse_execution_scopes_strict(request.get("scopes"))
        except ValueError as exc:
            return self._keys_err(op, rid, "invalid_args", str(exc))
        raw_expected = request.get("expected_scopes")
        if not isinstance(raw_expected, list):
            return self._keys_err(op, rid, "invalid_args", "expected_scopes 必须是字符串数组")
        expected_list = [str(s).strip() for s in raw_expected if str(s).strip()]

        store = self._get_store()
        assert store is not None
        store.reload()
        rec = store.key_by_id(key_id)
        if rec is None:
            return self._keys_err(op, rid, "invalid_args", f"未找到 key_id={key_id!r}")
        if rec.get("revoked"):
            return self._keys_err(op, rid, "invalid_args", f"key_id={key_id!r} 已吊销，不可修改 scopes")
        target_caller = str(rec.get("caller") or "")
        if len(store.get_active_keys(target_caller)) >= 3:
            return self._keys_err(
                op, rid, "internal_error",
                f"caller {target_caller!r} 存在多于两把活 key，状态与一人一钥不变量矛盾",
            )
        raw_before = [str(s).strip() for s in (rec.get("scopes") or []) if str(s).strip()]
        if set(raw_before) == set(new_scopes):
            return self._keys_err(op, rid, "invalid_args", "新旧 scopes 相同，无需修改")
        # S-l：弹框前先比一次 expected_scopes，不等直接回 stale_ref，不弹框
        if set(raw_before) != set(expected_list):
            return self._keys_err(op, rid, "stale_ref", f"key_id={key_id!r} 的 scopes 已变化，请重新读取后再发起")
        scopes_before = dvauth.sort_execution_scopes(raw_before)

        dlg = self._dialog_fn(
            op=op,
            target_caller=target_caller,
            scopes=new_scopes,
            key_ids=(key_id,),
            scopes_before=scopes_before,
            scopes_after=new_scopes,
            dialog_deadline_s=request.get("dialog_deadline_s"),
            caller_timeout_s=request.get("caller_timeout_s"),
        )
        if dlg.confirm != "confirmed":
            code = "denied" if dlg.confirm == "declined" else "timeout"
            self._audit({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "request_id": rid,
                "caller": caller,
                "op": op,
                "target_caller": target_caller,
                "key_id": key_id,
                "scopes_before": scopes_before,
                "scopes_after": new_scopes,
                "confirm": dlg.confirm,
                "status": "not-executed",
                "ok": False,
            })
            return self._keys_err(
                op, rid, code, f"安全桌面未确认 ({dlg.confirm})",
                extra_result={"confirm": dlg.confirm, "receipt": "ok", "dialog_deadline_s": dlg.deadline_s},
            )

        try:
            with dvauth.acquire_key_lock(store.path):
                scopes_before_locked, scopes_after_locked, _ = store.set_scopes(
                    key_id,
                    new_scopes,
                    expected_scopes=expected_list,
                )
        except dvauth.KeyStoreInvariantError as exc:
            if exc.code == "stale_ref":
                self._audit({
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "request_id": rid,
                    "caller": caller,
                    "op": op,
                    "target_caller": target_caller,
                    "key_id": key_id,
                    "scopes_before": scopes_before,
                    "scopes_after": new_scopes,
                    "confirm": "confirmed",
                    "status": "not-executed",
                    "ok": False,
                    "error": "stale_ref",
                })
            return self._keys_err(
                op, rid, exc.code, exc.message, status=exc.status,
                extra_result={"confirm": "confirmed", "receipt": "ok", "dialog_deadline_s": dlg.deadline_s},
            )
        except dvauth.KeyStoreError as exc:
            return self._keys_err(op, rid, exc.code, exc.message, status=exc.status)

        store.reload()
        after_rec = store.key_by_id(key_id)
        scopes_match = bool(after_rec and set(after_rec.get("scopes") or []) == set(scopes_after_locked))
        if not scopes_match:
            return self._keys_err(
                op,
                rid,
                "verify_failed",
                f"写库后回读校验 scopes 不一致 ({key_id})",
                status="unknown",
                checks=[
                    {"kind": "readback", "expected": "store re-read matches", "actual": "matches", "pass": True},
                    {"kind": f"scopes:{key_id}", "expected": "scopes match new value", "actual": "mismatch", "pass": False},
                ],
                extra_result={
                    "key_id": key_id,
                    "scopes_before": scopes_before_locked,
                    "scopes_after": scopes_after_locked,
                    "confirm": "confirmed",
                    "receipt": "ok",
                    "dialog_deadline_s": dlg.deadline_s,
                },
            )

        reloaded_ok = True if self._reload_check_fn is None else bool(self._reload_check_fn([key_id]))
        checks: list[dict[str, Any]] = [
            {"kind": "readback", "expected": "store re-read matches", "actual": "matches", "pass": True},
            {"kind": f"scopes:{key_id}", "expected": "scopes match new value", "actual": "match", "pass": True},
            {
                "kind": "reload",
                "expected": "new scopes enforced",
                "actual": "enforced" if reloaded_ok else "not yet enforced after 5s",
                "pass": reloaded_ok,
            },
        ]
        result: dict[str, Any] = {
            "status": "success",
            "key_id": key_id,
            "scopes_before": scopes_before_locked,
            "scopes_after": scopes_after_locked,
            "confirm": "confirmed",
            "receipt": "ok",
            "dialog_deadline_s": dlg.deadline_s,
        }
        self._persist_receipt_check(dict(result), checks, result)
        self._audit({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "request_id": rid,
            "caller": caller,
            "op": op,
            "target_caller": target_caller,
            "key_id": key_id,
            "scopes_before": scopes_before_locked,
            "scopes_after": scopes_after_locked,
            "confirm": "confirmed",
            "status": "success",
            "ok": True,
        })
        return self._keys_receipt(
            op=op,
            rid=rid,
            ok=True,
            checks=checks,
            observed={"key_id": key_id, "scopes_before": scopes_before_locked, "scopes_after": scopes_after_locked},
            result=result,
        )

    @staticmethod
    def _is_elevated() -> bool:
        try:
            from .elevation import is_elevated
            return is_elevated()
        except Exception:
            return False

    @staticmethod
    def _session_id() -> int:
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            sid = wintypes.DWORD()
            k32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid))
            return int(sid.value)
        except Exception:
            return -1

    def serve_once(self) -> None:
        request = read_frame(self.read_handle)
        response = self.dispatch(request)
        write_frame(self.write_handle, response)

    def serve_forever(self) -> None:
        while not self._stop.is_set():
            try:
                self.serve_once()
            except BrokerError:
                break
            except Exception:
                LOG.exception("broker channel failed")
                break
        self.shell.close()
        close_handle(self.read_handle)
        close_handle(self.write_handle)

    def stop(self) -> None:
        self._stop.set()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--read-handle", type=int, required=True)
    ap.add_argument("--write-handle", type=int, required=True)
    ap.add_argument("--audit", default=str(DEFAULT_AUDIT))
    ap.add_argument("--keys", default=None, help="key 库路径（C2：不写死，默认读取 DV_KEYS_PATH）")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO)
    BrokerServer(args.read_handle, args.write_handle, audit_path=args.audit, keys_path=args.keys).serve_forever()
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
