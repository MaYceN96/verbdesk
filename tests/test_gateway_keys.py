"""网关域（gateway / API key 派发）v0.7 隔离测试套件（假 broker + 临时 key 库）。"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path
from typing import Any

from dv import auth as dvauth
from dv import gateway_keys as dvgw
from dv import owner_console as dvconsole
from dv.broker_transport import BrokerError
from dv.entry import mcp as dvmcp
from dv.receipt import CONTRACT_VERSION


class FakeBroker:
    """隔离测试用假 broker：模拟安全桌面确认、写库、回读与故障注入。"""

    def __init__(self, store: dvauth.KeyStore) -> None:
        self.store = store
        self.available = True
        self.confirm_mode = "confirmed"  # confirmed | declined | timeout | broken_pipe
        self.inject_rotate_partial = False
        self.inject_readback_fail = False
        self.inject_receipt_fail = False
        self.inject_audit_unwritable = False
        self.inject_skip_store_revoke = False
        self.last_dialog_params: dict[str, Any] = {}
        self.calls: list[dict[str, Any]] = []
        self.last_plaintext: str | None = None

    def keys_set_scopes(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"op": "keys_set_scopes", **kwargs})
        pre = self._check_pre(kwargs)
        if pre is not None:
            return pre
        key_id = kwargs["key_id"]
        scopes = kwargs["scopes"]
        expected_scopes = kwargs["expected_scopes"]
        try:
            before, after, _ = self.store.set_scopes(key_id, scopes, expected_scopes=expected_scopes)
        except dvauth.KeyStoreError as exc:
            return {
                "ok": False,
                "checks": [],
                "result": {"status": exc.status, "confirm": "confirmed", "receipt": "ok", "dialog_deadline_s": 150},
                "error": {"code": exc.code, "message": exc.message},
            }
        return {
            "ok": True,
            "checks": [
                {"kind": "readback", "expected": "store re-read matches", "actual": "matches", "pass": True},
                {"kind": f"scopes:{key_id}", "expected": "scopes match new value", "actual": "match", "pass": True},
                {"kind": "reload", "expected": "new scopes enforced", "actual": "enforced", "pass": True},
            ],
            "result": {
                "status": "success",
                "key_id": key_id,
                "scopes_before": before,
                "scopes_after": after,
                "confirm": "confirmed",
                "receipt": "ok",
                "dialog_deadline_s": 150,
            },
        }

    def health(self) -> dict[str, Any]:
        return {"ok": self.available, "elevated": self.available, "status": "ok" if self.available else "unavailable"}

    def _check_pre(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        if not self.available or self.confirm_mode == "broken_pipe":
            raise BrokerError("unavailable", "broker pipe broken")
        if self.inject_audit_unwritable:
            return {
                "ok": False,
                "checks": [],
                "result": {"status": "not-executed"},
                "error": {"code": "provider_unavailable", "message": "broker audit unwritable"},
            }
        return None

    def keys_create(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"op": "keys_create", **kwargs})
        pre = self._check_pre(kwargs)
        if pre is not None:
            return pre
        self.last_dialog_params = {
            "op": "keys_create",
            "target_caller": kwargs["target_caller"],
            "scopes": list(kwargs["scopes"]),
        }
        if self.confirm_mode == "declined":
            return {
                "ok": False,
                "checks": [],
                "result": {"status": "not-executed", "confirm": "declined", "receipt": "ok", "dialog_deadline_s": 150},
                "error": {"code": "denied", "message": "owner declined"},
            }
        if self.confirm_mode == "timeout":
            return {
                "ok": False,
                "checks": [],
                "result": {"status": "not-executed", "confirm": "timeout", "receipt": "ok", "dialog_deadline_s": 150},
                "error": {"code": "timeout", "message": "dialog deadline reached"},
            }
        if self.inject_readback_fail:
            return {
                "ok": False,
                "checks": [{"kind": "readback", "expected": "store re-read matches", "actual": "mismatch", "pass": False}],
                "result": {"status": "unknown", "confirm": "confirmed", "receipt": "ok", "dialog_deadline_s": 150},
                "error": {"code": "verify_failed", "message": "readback mismatch"},
            }
        try:
            key, entry = self.store.create(
                kwargs["target_caller"],
                kwargs["scopes"],
                kwargs.get("note", ""),
                execution_only=True,
            )
            self.last_plaintext = key
        except dvauth.KeyStoreError as exc:
            return {
                "ok": False,
                "checks": [],
                "result": {"status": exc.status},
                "error": {"code": exc.code, "message": exc.message},
            }
        if self.inject_receipt_fail:
            return {
                "ok": True,
                "checks": [
                    {"kind": "readback", "expected": "store re-read matches", "actual": "matches", "pass": True},
                    {"kind": "receipt", "expected": "receipt persisted", "actual": "write failed: disk full", "pass": False},
                ],
                "result": {
                    "status": "success",
                    "key_id": entry["id"],
                    "confirm": "confirmed",
                    "receipt": "failed",
                    "dialog_deadline_s": 150,
                },
            }
        return {
            "ok": True,
            "checks": [{"kind": "readback", "expected": "store re-read matches", "actual": "matches", "pass": True}],
            "result": {
                "status": "success",
                "key_id": entry["id"],
                "plaintext": key,
                "confirm": "confirmed",
                "receipt": "ok",
                "dialog_deadline_s": 150,
            },
        }

    def keys_revoke(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"op": "keys_revoke", **kwargs})
        pre = self._check_pre(kwargs)
        if pre is not None:
            return pre
        if self.confirm_mode == "declined":
            return {
                "ok": False,
                "checks": [],
                "result": {"status": "not-executed", "confirm": "declined", "receipt": "ok", "dialog_deadline_s": 150},
                "error": {"code": "denied", "message": "owner declined"},
            }
        if self.confirm_mode == "timeout":
            return {
                "ok": False,
                "checks": [],
                "result": {"status": "not-executed", "confirm": "timeout", "receipt": "ok", "dialog_deadline_s": 150},
                "error": {"code": "timeout", "message": "dialog deadline reached"},
            }
        kid = kwargs.get("key_id") or ""
        tc = kwargs.get("target_caller") or ""
        with self.store._lock:
            entries = list(self.store._entries)
            revoked_ids = [
                str(e["id"])
                for e in entries
                if not e.get("revoked")
                and ((kid and tc and e.get("id") == kid and e.get("caller") == tc)
                     or (kid and not tc and e.get("id") == kid)
                     or (tc and not kid and e.get("caller") == tc))
            ]
        if self.inject_skip_store_revoke:
            return {
                "ok": True,
                "checks": [],
                "result": {
                    "status": "success",
                    "revoked": len(revoked_ids),
                    "revoked_key_ids": revoked_ids,
                    "confirm": "confirmed",
                    "receipt": "ok",
                    "dialog_deadline_s": 150,
                },
            }
        try:
            n = self.store.revoke(key_id=kid, caller=tc)
        except dvauth.KeyStoreError as exc:
            return {
                "ok": False,
                "checks": [],
                "result": {"status": exc.status},
                "error": {"code": exc.code, "message": exc.message},
            }
        return {
            "ok": True,
            "checks": [],
            "result": {
                "status": "success",
                "revoked": n,
                "revoked_key_ids": revoked_ids,
                "confirm": "confirmed",
                "receipt": "ok",
                "dialog_deadline_s": 150,
            },
        }

    def keys_rotate(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"op": "keys_rotate", **kwargs})
        pre = self._check_pre(kwargs)
        if pre is not None:
            return pre
        try:
            res = self.store.rotate(
                kwargs["target_caller"],
                kwargs["scopes"],
                kwargs.get("note", "rotated"),
                execution_only=True,
                inject_revoke_fail=self.inject_rotate_partial,
            )
            self.last_plaintext = res["key"]
        except dvauth.KeyStoreError as exc:
            return {
                "ok": False,
                "checks": [],
                "result": {"status": exc.status},
                "error": {"code": exc.code, "message": exc.message},
            }
        entry = res["entry"]
        checks: list[dict[str, Any]] = [
            {"kind": "readback", "expected": "new key present in store", "actual": "present", "pass": True},
        ]
        for pid in res["pending_key_ids"]:
            checks.append({
                "kind": f"revoke:{pid}",
                "expected": "revoked",
                "actual": "broker revoke failed",
                "pass": False,
            })
        return {
            "ok": True,
            "checks": checks,
            "result": {
                "status": "success",
                "key_id": entry["id"],
                "plaintext": res["key"],
                "revoked_old": res["revoked_old"],
                "revoked_key_ids": res["revoked_key_ids"],
                "pending_key_ids": res["pending_key_ids"],
                "full_access_carried": res["full_access_carried"],
                "confirm": "confirmed",
                "receipt": "ok",
                "dialog_deadline_s": 150,
            },
        }


class GatewayKeysTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.keys_path = self.root / "api-keys.json"
        self.audit_path = self.root / "audit-gateway.jsonl"
        self.store = dvauth.KeyStore(self.keys_path)
        self.mgr_key, self.mgr_entry = self.store.create("owner_mgr", ["gui", "shell"])
        self.store.set_manager("owner_mgr", True)
        self.user_key, self.user_entry = self.store.create("alice", ["gui"])
        self.mgr_agent = self.store.authenticate(self.mgr_key)
        self.user_agent = self.store.authenticate(self.user_key)
        assert self.mgr_agent is not None
        assert self.user_agent is not None
        self.broker = FakeBroker(self.store)
        self.audit = dvgw.GatewayAuditWriter(self.audit_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _call(self, verb: str, args: dict[str, Any], agent: dvauth.Agent | None = None, **kw: Any) -> dict[str, Any]:
        return dvgw.dispatch_gateway_verb(
            verb,
            args,
            agent or self.mgr_agent,
            store=self.store,
            broker=self.broker,
            audit=self.audit,
            **kw,
        )

    def test_whoami_and_roster_visibility(self) -> None:
        r_user = self._call("whoami", {}, agent=self.user_agent)
        self.assertTrue(r_user["ok"])
        self.assertEqual(r_user["result"]["caller"], "alice")
        self.assertFalse(r_user["result"]["is_manager"])

        # 非名册 caller 硬调管理动词 → denied
        r_denied = self._call("keys_list", {}, agent=self.user_agent)
        self.assertFalse(r_denied["ok"])
        self.assertEqual(r_denied["error"]["code"], "denied")

    def test_a3_no_full_access_verb_and_not_in_scopes(self) -> None:
        all_verbs = {s["verb"] for s in dvgw.IDENTITY_VERB_SPECS + dvgw.MANAGEMENT_VERB_SPECS}
        self.assertNotIn("grant_full_access", all_verbs)
        self.assertNotIn("full_access", all_verbs)
        # keys_create 不允许 admin 或未知 scope
        r = self._call("keys_create", {"target_caller": "bob", "scopes": ["gui", "admin"]})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "invalid_args")

    def test_a4_revoke_reload_and_timeout_example2(self) -> None:
        # 正常 revoke 后立即用旧 key 鉴权被拒
        r = self._call("keys_revoke", {"target_caller": "alice"})
        self.assertTrue(r["ok"])
        self.assertTrue(r["verified"])
        self.assertIsNone(self.store.authenticate(self.user_key))

        # 注入重读超时 → 对照示例 2
        self.bob_key, self.bob_entry = self.store.create("bob", ["gui"])
        self.broker.inject_skip_store_revoke = True
        r_to = self._call("keys_revoke", {"key_id": self.bob_entry["id"]}, reload_timeout_s=0.1)
        self.assertTrue(r_to["ok"])
        self.assertFalse(r_to["verified"])
        self.assertEqual(r_to["result"]["status"], "success")
        self.assertEqual(r_to["checks"][0]["kind"], "reload")
        self.assertFalse(r_to["checks"][0]["pass"])

    def test_a5_a6_full_access_carry_on_rotate_not_on_recreate(self) -> None:
        self.store.set_full_access(self.user_entry["id"], True)
        self.store.reload()
        agent = self.store.authenticate(self.user_key)
        assert agent is not None
        self.assertTrue(agent.has("shell:elevated"))
        self.assertFalse(agent.has("admin"))  # 满权永不含管理类

        # A5: rotate 继承 full_access
        r_rot = self._call("keys_rotate", {"target_caller": "alice", "scopes": ["gui"]})
        self.assertTrue(r_rot["ok"])
        self.assertTrue(r_rot["result"]["full_access_carried"])
        new_id = r_rot["result"]["key_id"]
        self.assertTrue(self.store.key_by_id(new_id)["full_access"])

        # A6: 吊销后重签不继承 full_access
        self._call("keys_revoke", {"key_id": new_id})
        r_cre = self._call("keys_create", {"target_caller": "alice", "scopes": ["gui"]})
        self.assertTrue(r_cre["ok"])
        self.assertFalse(self.store.key_by_id(r_cre["result"]["key_id"])["full_access"])

    def test_a7_no_plaintext_in_receipt_or_audit(self) -> None:
        r = self._call("keys_create", {"target_caller": "charlie", "scopes": ["gui"]})
        self.assertTrue(r["ok"])
        pt = self.broker.last_plaintext
        assert pt is not None
        self.assertNotIn(pt, json.dumps(r, ensure_ascii=False))
        self.assertNotIn(pt, self.audit_path.read_text(encoding="utf-8"))

    def test_a8_rotate_partial_and_recover_example1(self) -> None:
        self.broker.inject_rotate_partial = True
        r = self._call("keys_rotate", {"target_caller": "alice", "scopes": ["gui"]})
        self.assertTrue(r["ok"])
        self.assertFalse(r["verified"])
        self.assertEqual(r["result"]["status"], "success")
        self.assertEqual(r["result"]["pending_key_ids"], [self.user_entry["id"]])
        self.assertEqual(r["checks"][1]["kind"], f"revoke:{self.user_entry['id']}")
        self.assertFalse(r["checks"][1]["pass"])

        # A14b: 窗口期 create / rotate 均被拒
        r_c = self._call("keys_create", {"target_caller": "alice", "scopes": ["gui"]})
        self.assertFalse(r_c["ok"])
        self.assertEqual(r_c["error"]["code"], "invalid_args")
        r_r = self._call("keys_rotate", {"target_caller": "alice", "scopes": ["gui"]})
        self.assertFalse(r_r["ok"])
        self.assertEqual(r_r["error"]["code"], "invalid_args")

        # 补撤较早那把后恢复一人一钥
        r_rev = self._call("keys_revoke", {"key_id": self.user_entry["id"]})
        self.assertTrue(r_rev["ok"])
        self.assertEqual(len(self.store.get_active_keys("alice")), 1)

    def test_a9_audit_unwritable_fail_closed(self) -> None:
        bad_audit = dvgw.GatewayAuditWriter(self.root / "nonexistent_dir_file")
        # 创建同名普通文件阻断 mkdir
        (self.root / "nonexistent_dir_file").write_text("block", encoding="utf-8")
        bad_audit2 = dvgw.GatewayAuditWriter(self.root / "nonexistent_dir_file" / "audit.jsonl")
        r1 = dvgw.dispatch_gateway_verb(
            "keys_create",
            {"target_caller": "dave", "scopes": ["gui"]},
            self.mgr_agent,
            store=self.store,
            broker=self.broker,
            audit=bad_audit2,
        )
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["error"]["code"], "provider_unavailable")
        self.assertEqual(r1["result"]["status"], "not-executed")
        self.assertEqual(len(self.broker.calls), 0)

        # broker 侧审计不可写
        self.broker.inject_audit_unwritable = True
        r2 = self._call("keys_create", {"target_caller": "dave", "scopes": ["gui"]})
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["error"]["code"], "provider_unavailable")
        self.assertEqual(r2["result"]["status"], "not-executed")

    def test_a10_readback_fail_and_receipt_fail_example3(self) -> None:
        self.broker.inject_readback_fail = True
        r1 = self._call("keys_create", {"target_caller": "erin", "scopes": ["gui"]})
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["error"]["code"], "verify_failed")
        self.assertEqual(r1["result"]["status"], "unknown")

        self.broker.inject_readback_fail = False
        self.broker.inject_receipt_fail = True
        r2 = self._call("keys_create", {"target_caller": "erin", "scopes": ["gui"]})
        self.assertTrue(r2["ok"])
        self.assertFalse(r2["verified"])
        self.assertEqual(r2["result"]["status"], "success")
        self.assertEqual(r2["result"]["receipt"], "failed")
        self.assertEqual(r2["checks"][1]["kind"], "receipt")
        self.assertFalse(r2["checks"][1]["pass"])

    def test_a11_a12_a14_a14c_a15b_and_timeout(self) -> None:
        # A11: 超时未确认 → not-executed
        self.broker.confirm_mode = "timeout"
        r11 = self._call("keys_revoke", {"target_caller": "alice"})
        self.assertFalse(r11["ok"])
        self.assertEqual(r11["error"]["code"], "timeout")
        self.assertEqual(r11["result"]["status"], "not-executed")
        self.assertIsNotNone(self.store.authenticate(self.user_key))

        # A12: 未定义字段（如 confirm=True）→ invalid_args，不调 broker
        self.broker.confirm_mode = "confirmed"
        r12 = self._call("keys_create", {"target_caller": "frank", "scopes": ["gui"], "confirm": True})
        self.assertFalse(r12["ok"])
        self.assertEqual(r12["error"]["code"], "invalid_args")
        self.assertEqual(len(self.broker.calls), 1)  # 只有上面 A11 的那次

        # A14: 已有活 key 调 create → invalid_args
        r14 = self._call("keys_create", {"target_caller": "alice", "scopes": ["gui"]})
        self.assertFalse(r14["ok"])
        self.assertEqual(r14["error"]["code"], "invalid_args")

        # A14c: 没有活 key 调 rotate → invalid_args
        r14c = self._call("keys_rotate", {"target_caller": "nobody", "scopes": ["gui"]})
        self.assertFalse(r14c["ok"])
        self.assertEqual(r14c["error"]["code"], "invalid_args")

        # A15b (G1): key_id 属 alice、target_caller 写 owner_mgr → invalid_args
        r15b = self._call("keys_revoke", {"key_id": self.user_entry["id"], "target_caller": "owner_mgr"})
        self.assertFalse(r15b["ok"])
        self.assertEqual(r15b["error"]["code"], "invalid_args")

        # 对话框期限放不下（caller_timeout_s < 40）→ invalid_args
        r_short = self._call("keys_create", {"target_caller": "frank", "scopes": ["gui"], "caller_timeout_s": 30})
        self.assertFalse(r_short["ok"])
        self.assertEqual(r_short["error"]["code"], "invalid_args")

    def test_s_m_client_timeout_synthesis(self) -> None:
        rec = dvgw.synthesize_client_timeout_receipt("keys_create", 180.0)
        self.assertFalse(rec["ok"])
        self.assertEqual(rec["error"]["code"], "timeout")
        self.assertEqual(rec["result"]["status"], "unknown")
        self.assertEqual(rec["contract_version"], CONTRACT_VERSION)

    def test_s_n_three_active_keys_internal_error(self) -> None:
        # 手造同一 caller 三把 active
        raw = json.loads(self.keys_path.read_text(encoding="utf-8"))
        for i in range(2):
            raw["keys"].append({
                "id": f"k_extra{i}",
                "caller": "alice",
                "scopes": ["gui"],
                "hash": f"deadbeef{i}",
                "created": "2026-11-27T00:00:00",
                "note": "",
                "revoked": False,
                "full_access": False,
            })
        self.keys_path.write_text(json.dumps(raw), encoding="utf-8")
        self.store._mtime = 0.0
        self.store.reload()

        for verb, args in [
            ("keys_create", {"target_caller": "alice", "scopes": ["gui"]}),
            ("keys_rotate", {"target_caller": "alice", "scopes": ["gui"]}),
            ("keys_revoke", {"target_caller": "alice"}),
        ]:
            r = self._call(verb, args)
            self.assertFalse(r["ok"])
            self.assertEqual(r["error"]["code"], "internal_error")

    def test_b4_replace_retry_and_busy(self) -> None:
        attempts = {"n": 0}
        real_replace = dvauth.os.replace

        def flaky_replace(src: Path, dst: Path) -> None:
            attempts["n"] += 1
            if attempts["n"] <= 2:
                raise PermissionError(5, "Access is denied")
            real_replace(src, dst)

        self.store._replace_fn = flaky_replace
        key, entry = self.store.create("grace", ["gui"])
        self.assertTrue(key.startswith("dv_"))
        self.assertEqual(attempts["n"], 3)

        # 持续被占超过 5 次 → busy + not-executed 且 tmp 清理
        def always_locked(src: Path, dst: Path) -> None:
            raise PermissionError(5, "Access is denied")

        self.store._replace_fn = always_locked
        with self.assertRaises(dvauth.KeyStoreBusyError) as ctx:
            self.store.create("heidi", ["gui"])
        self.assertEqual(ctx.exception.code, "busy")
        self.assertEqual(ctx.exception.status, "not-executed")
        self.assertFalse(self.keys_path.with_suffix(".tmp").exists())

    def test_h4_lock_contention_busy(self) -> None:
        # 另一个线程占住 api-keys.lock 超过 2 秒 → busy
        held = threading.Event()
        release = threading.Event()

        def hold_lock() -> None:
            with dvauth.acquire_key_lock(self.keys_path, timeout_s=5.0):
                held.set()
                release.wait(timeout=3.0)

        t = threading.Thread(target=hold_lock, daemon=True)
        t.start()
        self.assertTrue(held.wait(timeout=2.0))
        try:
            with self.assertRaises(dvauth.KeyStoreBusyError) as ctx:
                self.store.create("ivan", ["gui"])
            self.assertEqual(ctx.exception.code, "busy")
        finally:
            release.set()
            t.join(timeout=2.0)

    def test_e1_tiebreaker_and_e2_preserve_top_fields(self) -> None:
        raw = json.loads(self.keys_path.read_text(encoding="utf-8"))
        raw["custom_top_field"] = {"keep": True}
        self.keys_path.write_text(json.dumps(raw), encoding="utf-8")
        self.store._mtime = 0.0
        self.store.reload()

        self.store.create("judy", ["gui"])
        after = json.loads(self.keys_path.read_text(encoding="utf-8"))
        self.assertEqual(after.get("custom_top_field"), {"keep": True})
        self.assertEqual(after.get("managers"), ["owner_mgr"])

        # E1: 同秒 created 时按数组位置定新旧
        e1 = {"id": "k_first", "caller": "tie", "created": "2026-11-27T01:00:00", "revoked": False}
        e2 = {"id": "k_second", "caller": "tie", "created": "2026-11-27T01:00:00", "revoked": False}
        ordered = dvauth.KeyStore.active_keys_for("tie", [e1, e2])
        self.assertEqual([e["id"] for e in ordered], ["k_first", "k_second"])

    def test_cli_dv_keys_aligned(self) -> None:
        cli = Path(__file__).resolve().parent.parent / "bin" / "dv-keys.py"
        # CLI create 对已有活 key 的 alice 应被拒
        p1 = subprocess.run(
            [sys.executable, str(cli), "--keys", str(self.keys_path), "create", "--caller", "alice", "--scopes", "gui"],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
        self.assertNotEqual(p1.returncode, 0)
        d1 = json.loads(p1.stdout)
        self.assertFalse(d1["ok"])
        self.assertEqual(d1["error"]["code"], "invalid_args")

        # K1: CLI create 成功时 stdout JSON 绝不含明文，明文只在 stderr
        p_ok = subprocess.run(
            [sys.executable, str(cli), "--keys", str(self.keys_path), "create", "--caller", "cli_new", "--scopes", "gui"],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
        self.assertEqual(p_ok.returncode, 0, msg=p_ok.stderr)
        d_ok = json.loads(p_ok.stdout)
        self.assertTrue(d_ok["ok"])
        self.assertNotIn("key", d_ok)
        self.assertNotIn("key", d_ok["result"])
        self.assertNotIn("dv_", p_ok.stdout)
        self.assertIn("DV_API_KEY=dv_", p_ok.stderr)

        # K2: 非交互 stdin 拒绝满权与名册修改
        for subcmd in [
            ["manager-add", "--caller", "alice"],
            ["manager-remove", "--caller", "owner_mgr"],
            ["grant-full-access", "--id", self.user_entry["id"]],
            ["revoke-full-access", "--id", self.user_entry["id"]],
        ]:
            pk2 = subprocess.run(
                [sys.executable, str(cli), "--keys", str(self.keys_path), *subcmd],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertNotEqual(pk2.returncode, 0)
            self.assertTrue(pk2.stdout.strip(), msg=f"subcmd={subcmd} stderr={pk2.stderr}")
            dk2 = json.loads(pk2.stdout)
            self.assertFalse(dk2["ok"])
            self.assertEqual(dk2["error"]["code"], "denied")

        # S9: 交互确认输入 "yes" 必须被拒，只认目标名
        import importlib.util
        spec = importlib.util.spec_from_file_location("dv_keys_cli", str(cli))
        assert spec and spec.loader
        dv_keys_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(dv_keys_mod)
        with unittest.mock.patch.object(dv_keys_mod, "_is_interactive_stdin", return_value=True):
            with unittest.mock.patch.object(dv_keys_mod.sys.stdin, "readline", return_value="yes\n"):
                err_yes = dv_keys_mod._require_interactive_confirm("manager", "加入名册", "alice")
                self.assertIsNotNone(err_yes)
            with unittest.mock.patch.object(dv_keys_mod.sys.stdin, "readline", return_value="alice\n"):
                err_exact = dv_keys_mod._require_interactive_confirm("manager", "加入名册", "alice")
                self.assertIsNone(err_exact)

        # S8: 非交互 stdin 拒绝 console-password
        p_cp = subprocess.run(
            [sys.executable, str(cli), "--keys", str(self.keys_path), "console-password"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", check=False,
        )
        self.assertNotEqual(p_cp.returncode, 0)
        self.assertEqual(json.loads(p_cp.stdout)["error"]["code"], "denied")

        # CLI rotate 对 alice 应返回六字段回执
        p2 = subprocess.run(
            [sys.executable, str(cli), "--keys", str(self.keys_path), "rotate", "--caller", "alice", "--scopes", "gui,shell"],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
        self.assertEqual(p2.returncode, 0, msg=p2.stderr)
        d2 = json.loads(p2.stdout)
        self.assertTrue(d2["ok"])
        self.assertTrue(d2["verified"])
        self.assertEqual(d2["result"]["status"], "success")
        self.assertEqual(d2["contract_version"], CONTRACT_VERSION)

    def test_k3_channel_busy_not_unknown(self) -> None:
        class BusyBroker:
            available = True

            def keys_create(self, **kwargs: Any) -> dict[str, Any]:
                raise BrokerError("busy", "broker channel busy")

        r = dvgw.dispatch_gateway_verb(
            "keys_create",
            {"target_caller": "zoe", "scopes": ["gui"]},
            self.mgr_agent,
            store=self.store,
            broker=BusyBroker(),
            audit=self.audit,
        )
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "busy")
        self.assertEqual(r["result"]["status"], "not-executed")

    def test_k4_caller_timeout_s_and_margin(self) -> None:
        from dv.broker_client import InheritedBrokerClient
        from dv.entry.remote import RemoteApp

        sent: list[tuple[str, dict[str, Any]]] = []
        app = RemoteApp("http://127.0.0.1:56202", "dummy", allow_http=True, timeout=170)
        app.client._request = lambda path, payload=None: (sent.append((path, payload)) or {"ok": True, "result": {"status": "success"}})  # type: ignore[method-assign]
        res = app.call("keys_create", target_caller="k4_user", scopes=["gui"])
        self.assertTrue(res["ok"])
        self.assertEqual(sent[0][1]["args"]["caller_timeout_s"], 170)

        # 验证 mcp.Entry 也会带 caller_timeout_s（180）
        mcp_sent: list[dict[str, Any]] = []

        class StubApp:
            registry: list[Any] = []

            def call(self, verb: str, **kwargs: Any) -> dict[str, Any]:
                mcp_sent.append({"verb": verb, **kwargs})
                return {"ok": True, "result": {"status": "success"}}

        entry = dvmcp.Entry(StubApp(), caller="owner_mgr")
        entry.call_dv({"verb": "keys_create", "args": {"target_caller": "k4_mcp", "scopes": ["gui"]}})
        self.assertEqual(mcp_sent[0]["caller_timeout_s"], int(entry.timeout_s))

        # K4 (第 2 轮): 走真实 RemoteApp + MCP 入口，验证三者余量关系（dialog_upper < gateway_wait < client_timeout）
        remote_app = RemoteApp("http://127.0.0.1:56202", "dummy", allow_http=True, timeout=170)
        mcp_over_remote = dvmcp.Entry(remote_app, caller="owner_mgr")  # mcp 默认 180, remote 170
        mcp_payloads: list[dict[str, Any]] = []
        remote_app.client._request = lambda path, payload=None: (mcp_payloads.append(payload) or {"ok": True, "result": {"status": "success"}})  # type: ignore[method-assign]
        mcp_over_remote.call_dv({"verb": "keys_create", "args": {"target_caller": "k4_mcp_real", "scopes": ["gui"]}})
        sent_to = mcp_payloads[0]["args"]["caller_timeout_s"]
        self.assertEqual(sent_to, 170)  # min(180, 170)
        dialog_upper = min(170, sent_to - 10)
        gateway_wait = sent_to - 3
        self.assertLess(dialog_upper, gateway_wait)
        self.assertLess(gateway_wait, remote_app.timeout)

        # 验证 mcp.build() 也会把 DEFAULT_TIMEOUT_S 传给 RemoteApp
        with unittest.mock.patch("dv.client.load_config", return_value={"url": "http://127.0.0.1:56202", "api_key": "k", "allow_http": True}):
            built_entry = dvmcp.build()
        self.assertEqual(built_entry.app.timeout, dvmcp.DEFAULT_TIMEOUT_S)

        # 模拟 170s 超时客户端、165s 点确认：gateway 等 broker 时长为 170-3=167s > 165s，拿到真回执而非 unknown
        waits: list[float] = []
        bc = InheritedBrokerClient(read_handle=1, write_handle=2)
        orig_wait = threading.Event.wait

        def fake_wait(ev: threading.Event, timeout: float | None = None) -> bool:
            if timeout is not None:
                waits.append(timeout)
            return orig_wait(ev, timeout)

        with unittest.mock.patch("dv.broker_client.write_frame"), \
             unittest.mock.patch("dv.broker_client.read_frame", side_effect=lambda h: {"request_id": "req_1", "ok": True, "result": {"status": "success"}}), \
             unittest.mock.patch.object(threading.Event, "wait", fake_wait):
            out = bc.keys_create(caller="owner_mgr", target_caller="k4_user", scopes=["gui"], caller_timeout_s=170, request_id="req_1")
        self.assertTrue(out["ok"])
        self.assertEqual(out["result"]["status"], "success")
        self.assertTrue(any(w == 167.0 for w in waits))
        _ = orig_wait

    def test_k5_owner_console_requires_manager_auth(self) -> None:
        from http.server import HTTPServer
        from urllib import error as urlerr, request as urlreq
        from dv.entry import http as dvhttp

        orig_auth, orig_guard, orig_audit = dvhttp._AUTH, dvhttp._GUARD, dvhttp._GATEWAY_AUDIT
        dvhttp._AUTH = self.store
        dvhttp._GUARD = dvauth.Guard(self.store)
        dvhttp._GATEWAY_AUDIT = self.audit
        srv = HTTPServer(("127.0.0.1", 0), dvhttp.DVHTTPHandler)
        srv.config_path = str(self.root / "missing.json")  # type: ignore[attr-defined]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            host_hdr = {"Host": "127.0.0.1:56202"}
            # 无 key → 401
            with self.assertRaises(urlerr.HTTPError) as ctx1:
                urlreq.urlopen(urlreq.Request(base + "/console/state", headers=host_hdr))
            self.assertEqual(ctx1.exception.code, 401)
            # 非名册普通 key → 403 denied
            req2 = urlreq.Request(base + "/console/state", headers={**host_hdr, "X-API-Key": self.user_key})
            with self.assertRaises(urlerr.HTTPError) as ctx2:
                urlreq.urlopen(req2)
            self.assertEqual(ctx2.exception.code, 403)
            # 管理名册 key → 200
            req3 = urlreq.Request(base + "/console/state", headers={**host_hdr, "X-API-Key": self.mgr_key})
            with urlreq.urlopen(req3) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["ok"])
        finally:
            srv.shutdown()
            srv.server_close()
            dvhttp._AUTH, dvhttp._GUARD, dvhttp._GATEWAY_AUDIT = orig_auth, orig_guard, orig_audit

    def test_s8_console_password_login_and_session_expiry(self) -> None:
        from http.server import HTTPServer
        from urllib import error as urlerr, request as urlreq
        from dv.entry import http as dvhttp

        self.store.set_console_password("owner-secret-2026")
        raw_disk = self.keys_path.read_text(encoding="utf-8")
        self.assertNotIn("owner-secret-2026", raw_disk)

        orig_auth, orig_guard, orig_audit, orig_sess, orig_thr = (
            dvhttp._AUTH, dvhttp._GUARD, dvhttp._GATEWAY_AUDIT, dvhttp._CONSOLE_SESSIONS, dvhttp._CONSOLE_THROTTLE,
        )
        dvhttp._AUTH = self.store
        dvhttp._GUARD = dvauth.Guard(self.store)
        dvhttp._GATEWAY_AUDIT = self.audit
        dvhttp._CONSOLE_SESSIONS = dvconsole.ConsoleSessionStore(ttl_s=0.15)
        dvhttp._CONSOLE_THROTTLE = dvconsole.ConsoleLoginThrottle()
        srv = HTTPServer(("127.0.0.1", 0), dvhttp.DVHTTPHandler)
        srv.config_path = str(self.root / "missing.json")  # type: ignore[attr-defined]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            host_hdr = {"Host": "127.0.0.1:56202"}
            # 1. 无会话访问 /console/state 拒绝；访问 /console 只给登录框、不泄密
            with self.assertRaises(urlerr.HTTPError) as ctx_no_sess:
                urlreq.urlopen(urlreq.Request(base + "/console/state", headers=host_hdr))
            self.assertEqual(ctx_no_sess.exception.code, 401)
            with urlreq.urlopen(urlreq.Request(base + "/console", headers=host_hdr)) as r_login_page:
                html_login = r_login_page.read().decode("utf-8")
                self.assertIn("主人控制台登录", html_login)
                self.assertNotIn("owner_mgr", html_login)

            # 2. 错密码拒绝（C2 改 401）
            bad_req = urlreq.Request(
                base + "/console/login",
                data=json.dumps({"password": "wrong-password"}).encode("utf-8"),
                headers={**host_hdr, "Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urlerr.HTTPError) as ctx_bad_pw:
                urlreq.urlopen(bad_req)
            self.assertEqual(ctx_bad_pw.exception.code, 401)

            # 3. 正确密码 JSON 登录后回 session + expires_at、无 Set-Cookie；凭 X-Console-Session 读 /console/state
            ok_req = urlreq.Request(
                base + "/console/login",
                data=json.dumps({"password": "owner-secret-2026"}).encode("utf-8"),
                headers={**host_hdr, "Content-Type": "application/json"},
                method="POST",
            )
            with urlreq.urlopen(ok_req) as r_ok:
                self.assertEqual(r_ok.status, 200)
                self.assertIsNone(r_ok.headers.get("Set-Cookie"))
                login_body = json.loads(r_ok.read().decode("utf-8"))
                sess_tok = login_body["session"]
                self.assertTrue(login_body.get("expires_at"))

            state_req = urlreq.Request(base + "/console/state", headers={**host_hdr, "X-Console-Session": sess_tok})
            with urlreq.urlopen(state_req) as r_state:
                self.assertEqual(r_state.status, 200)
                st = json.loads(r_state.read().decode("utf-8"))
                self.assertTrue(st["ok"])
                self.assertIn("owner_mgr", st["managers"])
                self.assertTrue(all("is_manager" in k for k in st["keys"]))

            # 4. 会话过期后拒绝
            time.sleep(0.2)
            with self.assertRaises(urlerr.HTTPError) as ctx_exp:
                urlreq.urlopen(urlreq.Request(base + "/console/state", headers={**host_hdr, "X-Console-Session": sess_tok}))
            self.assertEqual(ctx_exp.exception.code, 401)
        finally:
            srv.shutdown()
            srv.server_close()
            dvhttp._AUTH, dvhttp._GUARD, dvhttp._GATEWAY_AUDIT, dvhttp._CONSOLE_SESSIONS, dvhttp._CONSOLE_THROTTLE = (
                orig_auth, orig_guard, orig_audit, orig_sess, orig_thr,
            )

    def test_s1_s2_audit_and_unexpected_broker_error(self) -> None:
        # S1: broker 成功后写审计抛异常，不冒 500，回执照发并在 observed 标出
        broken_audit = dvgw.GatewayAuditWriter(self.audit_path)
        broken_audit.write = lambda rec: (_ for _ in ()).throw(OSError("disk full"))  # type: ignore[method-assign]
        r1 = dvgw.dispatch_gateway_verb(
            "keys_create",
            {"target_caller": "s1_user", "scopes": ["gui"]},
            self.mgr_agent,
            store=self.store,
            broker=self.broker,
            audit=broken_audit,
        )
        self.assertTrue(r1["ok"])
        self.assertIn("disk full", r1["observed"]["gateway_audit_error"])

        # S2: 非 BrokerError 异常兜底 internal_error + unknown
        class CrashBroker:
            available = True

            def keys_create(self, **kwargs: Any) -> dict[str, Any]:
                raise RuntimeError("unexpected boom")

        r2 = dvgw.dispatch_gateway_verb(
            "keys_create",
            {"target_caller": "s2_user", "scopes": ["gui"]},
            self.mgr_agent,
            store=self.store,
            broker=CrashBroker(),
            audit=self.audit,
        )
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["error"]["code"], "internal_error")
        self.assertEqual(r2["result"]["status"], "unknown")

    def test_s6_same_second_create_rotate_partial_and_recover(self) -> None:
        # §8 第 25 项完整场景：同一秒建 key → 立刻 rotate → 撤旧失败 → 按数组位置认出旧 key 并补撤成功
        with unittest.mock.patch("dv.auth.time.strftime", return_value="2026-11-27T12:00:00"):
            r_cre = self._call("keys_create", {"target_caller": "same_sec", "scopes": ["gui"]})
            self.assertTrue(r_cre["ok"])
            old_id = r_cre["result"]["key_id"]

            self.broker.inject_rotate_partial = True
            r_rot = self._call("keys_rotate", {"target_caller": "same_sec", "scopes": ["gui", "shell"]})
            self.assertTrue(r_rot["ok"])
            self.assertFalse(r_rot["verified"])
            self.assertEqual(r_rot["result"]["pending_key_ids"], [old_id])

        # 按 keys 数组位置，较早那把必然是 old_id；补撤后恢复一人一钥
        r_rev = self._call("keys_revoke", {"key_id": old_id})
        self.assertTrue(r_rev["ok"])
        active = self.store.get_active_keys("same_sec")
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["id"], r_rot["result"]["key_id"])

    def test_owner_console_localhost_only(self) -> None:
        self.assertTrue(dvconsole.is_local_client(("127.0.0.1", 12345)))
        self.assertTrue(dvconsole.is_local_client(("::1", 12345)))
        self.assertFalse(dvconsole.is_local_client(("192.168.1.50", 12345)))
        st = dvconsole.console_state(
            store=self.store,
            gateway_audit_path=self.audit_path,
            broker_audit_path=self.root / "audit-elevated.jsonl",
            elevation_health={"ok": True},
        )
        page = dvconsole.render_console_html(st)
        self.assertIn("owner_mgr", page)
        self.assertNotIn(self.mgr_key, page)

    def test_gateway_26_to_30_set_scopes_and_reserved_names(self) -> None:
        # 26: 正常修改 scopes
        r_ok = self._call("keys_set_scopes", {
            "key_id": self.user_entry["id"],
            "scopes": ["shell", "gui"],
            "expected_scopes": ["gui"],
        })
        self.assertTrue(r_ok["ok"])
        self.assertTrue(r_ok["verified"])
        self.assertEqual([c["kind"] for c in r_ok["checks"]], ["readback", f"scopes:{self.user_entry['id']}", "reload"])
        self.assertEqual(r_ok["result"]["scopes_before"], ["gui"])
        self.assertEqual(r_ok["result"]["scopes_after"], ["gui", "shell"])

        # 27 & 28: 边界与写 admin
        for bad_scopes in [["gui", "shell"], [], ["gui", "bogus"], ["gui", "admin"], ["gui", "gui"]]:
            r_bad = self._call("keys_set_scopes", {
                "key_id": self.user_entry["id"],
                "scopes": bad_scopes,
                "expected_scopes": ["gui", "shell"],
            })
            self.assertFalse(r_bad["ok"])
            self.assertEqual(r_bad["error"]["code"], "invalid_args")

        # 29: stale_ref 快照核对
        r_stale = self._call("keys_set_scopes", {
            "key_id": self.user_entry["id"],
            "scopes": ["gui"],
            "expected_scopes": ["gui"],
        })
        self.assertFalse(r_stale["ok"])
        self.assertEqual(r_stale["error"]["code"], "stale_ref")

        # 30: 保留名 console / console:owner 拒绝；console2 通过
        for bad_name in ["console", "console:owner"]:
            r_res = self._call("keys_create", {"target_caller": bad_name, "scopes": ["gui"]})
            self.assertFalse(r_res["ok"])
            self.assertEqual(r_res["error"]["code"], "invalid_args")
        r_c2 = self._call("keys_create", {"target_caller": "console2", "scopes": ["gui"]})
        self.assertTrue(r_c2["ok"])

    def test_auth_bridge_c1_to_c9_full_acceptance(self) -> None:
        from http.server import HTTPServer
        from urllib import error as urlerr, parse as urlparse, request as urlreq
        from dv.entry import http as dvhttp

        # C8: 密码最短 8 位
        with self.assertRaises(ValueError):
            self.store.set_console_password("1234567")

        orig_auth, orig_guard, orig_audit, orig_sess, orig_thr, orig_elev = (
            dvhttp._AUTH, dvhttp._GUARD, dvhttp._GATEWAY_AUDIT,
            dvhttp._CONSOLE_SESSIONS, dvhttp._CONSOLE_THROTTLE, dvhttp._ELEV,
        )
        dvhttp._AUTH = self.store
        dvhttp._GUARD = dvauth.Guard(self.store)
        dvhttp._GATEWAY_AUDIT = self.audit
        dvhttp._CONSOLE_SESSIONS = dvconsole.ConsoleSessionStore(ttl_s=60.0)
        dvhttp._CONSOLE_THROTTLE = dvconsole.ConsoleLoginThrottle()
        dvhttp._ELEV = self.broker
        srv = HTTPServer(("127.0.0.1", 0), dvhttp.DVHTTPHandler)
        srv.config_path = str(self.root / "missing.json")  # type: ignore[attr-defined]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            host_hdr = {"Host": "127.0.0.1:56202"}

            # C2: 未设密码时登录 -> 401 denied
            with self.assertRaises(urlerr.HTTPError) as ctx_unset:
                urlreq.urlopen(urlreq.Request(
                    base + "/console/login",
                    data=json.dumps({"password": "any-password"}).encode("utf-8"),
                    headers={**host_hdr, "Content-Type": "application/json"},
                    method="POST",
                ))
            self.assertEqual(ctx_unset.exception.code, 401)
            dvhttp._CONSOLE_THROTTLE.record_success()

            # 设置 8 位以上密码
            self.store.set_console_password("owner-8char-pw")

            # C7: 伪造 Host -> 403；localhost:56202 -> 正常
            with self.assertRaises(urlerr.HTTPError) as ctx_host:
                urlreq.urlopen(urlreq.Request(base + "/console/state", headers={"Host": "evil.example"}))
            self.assertEqual(ctx_host.exception.code, 403)

            # C1: 表单登录只 Set-Cookie、303 重定向，响应体无令牌
            class _NoRedirect(urlreq.HTTPRedirectHandler):
                def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
                    return None

            opener = urlreq.build_opener(_NoRedirect)
            form_req = urlreq.Request(
                base + "/console/login",
                data=urlparse.urlencode({"password": "owner-8char-pw"}).encode("utf-8"),
                headers={**host_hdr, "Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with self.assertRaises(urlerr.HTTPError) as ctx_redir:
                opener.open(form_req)
            self.assertEqual(ctx_redir.exception.code, 303)
            form_cookie = (ctx_redir.exception.headers.get("Set-Cookie") or "").split(";", 1)[0]
            self.assertTrue(form_cookie.startswith(dvconsole.SESSION_COOKIE_NAME + "="))

            # C1: JSON 登录回 session + expires_at，不 Set-Cookie
            with urlreq.urlopen(urlreq.Request(
                base + "/console/login",
                data=json.dumps({"password": "owner-8char-pw"}).encode("utf-8"),
                headers={"Host": "localhost:56202", "Content-Type": "application/json"},
                method="POST",
            )) as r_json:
                self.assertEqual(r_json.status, 200)
                self.assertIsNone(r_json.headers.get("Set-Cookie"))
                sess_tok = json.loads(r_json.read().decode("utf-8"))["session"]

            # C6: 会话表只存令牌哈希，不存明文
            self.assertNotIn(sess_tok, dvhttp._CONSOLE_SESSIONS._sessions)

            # C3: 读端点认 X-Console-Session 头，每把 key 带 is_manager
            with urlreq.urlopen(urlreq.Request(base + "/console/state", headers={**host_hdr, "X-Console-Session": sess_tok})) as r_st:
                st = json.loads(r_st.read().decode("utf-8"))
                by_caller = {k["caller"]: k for k in st["keys"]}
                self.assertTrue(by_caller["owner_mgr"]["is_manager"])
                self.assertFalse(by_caller[self.user_entry["caller"]]["is_manager"])

            # C9: /console/action 只认头不认 cookie；带头可发起管理写且审计 caller="console"
            with self.assertRaises(urlerr.HTTPError) as ctx_cookie_act:
                urlreq.urlopen(urlreq.Request(
                    base + "/console/action",
                    data=json.dumps({"verb": "keys_create", "args": {"target_caller": "c9_fail", "scopes": ["gui"]}}).encode("utf-8"),
                    headers={**host_hdr, "Cookie": form_cookie, "Content-Type": "application/json"},
                    method="POST",
                ))
            self.assertEqual(ctx_cookie_act.exception.code, 401)

            with urlreq.urlopen(urlreq.Request(
                base + "/console/action",
                data=json.dumps({"verb": "keys_create", "args": {"target_caller": "c9_ok", "scopes": ["gui"]}}).encode("utf-8"),
                headers={**host_hdr, "X-Console-Session": sess_tok, "Content-Type": "application/json"},
                method="POST",
            )) as r_act:
                act_body = json.loads(r_act.read().decode("utf-8"))
                self.assertTrue(act_body["ok"])
            audit_rows = [json.loads(line) for line in self.audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(audit_rows[-1]["caller"], "console")

            # C5: 改密码换新 salt 后，旧凭据（头与 cookie）立即失效
            self.store.set_console_password("new-owner-pw-999")
            with self.assertRaises(urlerr.HTTPError) as ctx_c5_hdr:
                urlreq.urlopen(urlreq.Request(base + "/console/state", headers={**host_hdr, "X-Console-Session": sess_tok}))
            self.assertEqual(ctx_c5_hdr.exception.code, 401)
            with self.assertRaises(urlerr.HTTPError) as ctx_c5_ck:
                urlreq.urlopen(urlreq.Request(base + "/console/state", headers={**host_hdr, "Cookie": form_cookie}))
            self.assertEqual(ctx_c5_ck.exception.code, 401)

            # C4: 连错 5 次锁定，锁定期不跑 scrypt、不计失败，第 6 次带 retry_after_s
            for _ in range(5):
                with self.assertRaises(urlerr.HTTPError) as ctx_f:
                    urlreq.urlopen(urlreq.Request(
                        base + "/console/login",
                        data=json.dumps({"password": "bad-password"}).encode("utf-8"),
                        headers={**host_hdr, "Content-Type": "application/json"},
                        method="POST",
                    ))
                self.assertEqual(ctx_f.exception.code, 401)

            with unittest.mock.patch.object(self.store, "verify_console_password", side_effect=AssertionError("locked must not run scrypt")):
                with self.assertRaises(urlerr.HTTPError) as ctx_locked:
                    urlreq.urlopen(urlreq.Request(
                        base + "/console/login",
                        data=json.dumps({"password": "new-owner-pw-999"}).encode("utf-8"),
                        headers={**host_hdr, "Content-Type": "application/json"},
                        method="POST",
                    ))
                self.assertEqual(ctx_locked.exception.code, 401)
                locked_body = json.loads(ctx_locked.exception.read().decode("utf-8"))
                self.assertGreaterEqual(locked_body.get("retry_after_s", 0), 1)
        finally:
            srv.shutdown()
            srv.server_close()
            dvhttp._AUTH, dvhttp._GUARD, dvhttp._GATEWAY_AUDIT, dvhttp._CONSOLE_SESSIONS, dvhttp._CONSOLE_THROTTLE, dvhttp._ELEV = (
                orig_auth, orig_guard, orig_audit, orig_sess, orig_thr, orig_elev,
            )

    def test_gateway_31_to_33_plaintext_return(self) -> None:
        from http.server import HTTPServer
        from urllib import request as urlreq
        from dv.entry import http as dvhttp

        self.store.set_console_password("owner-pt-test-8")
        orig_auth, orig_guard, orig_audit, orig_sess, orig_thr, orig_elev = (
            dvhttp._AUTH, dvhttp._GUARD, dvhttp._GATEWAY_AUDIT,
            dvhttp._CONSOLE_SESSIONS, dvhttp._CONSOLE_THROTTLE, dvhttp._ELEV,
        )
        dvhttp._AUTH = self.store
        dvhttp._GUARD = dvauth.Guard(self.store)
        dvhttp._GATEWAY_AUDIT = self.audit
        dvhttp._CONSOLE_SESSIONS = dvconsole.ConsoleSessionStore(ttl_s=60.0)
        dvhttp._CONSOLE_THROTTLE = dvconsole.ConsoleLoginThrottle()
        dvhttp._ELEV = self.broker
        srv = HTTPServer(("127.0.0.1", 0), dvhttp.DVHTTPHandler)
        srv.config_path = str(self.root / "missing.json")  # type: ignore[attr-defined]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            host_hdr = {"Host": "127.0.0.1:56202"}

            with urlreq.urlopen(urlreq.Request(
                base + "/console/login",
                data=json.dumps({"password": "owner-pt-test-8"}).encode("utf-8"),
                headers={**host_hdr, "Content-Type": "application/json"},
                method="POST",
            )) as r_login:
                sess_tok = json.loads(r_login.read().decode("utf-8"))["session"]

            # 31: console 会话 keys_create 与 keys_rotate（含半完成）带 result.plaintext 与 Cache-Control: no-store
            with urlreq.urlopen(urlreq.Request(
                base + "/console/action",
                data=json.dumps({"verb": "keys_create", "args": {"target_caller": "gw_pt_user", "scopes": ["gui"]}}).encode("utf-8"),
                headers={**host_hdr, "X-Console-Session": sess_tok, "Content-Type": "application/json"},
                method="POST",
            )) as r_cre:
                self.assertEqual(r_cre.headers.get("Cache-Control"), "no-store")
                cre_body = json.loads(r_cre.read().decode("utf-8"))
                pt_cre = cre_body["result"].get("plaintext")
                self.assertEqual(pt_cre, self.broker.last_plaintext)
                self.assertIsNotNone(self.store.authenticate(pt_cre))

            self.broker.inject_rotate_partial = True
            with urlreq.urlopen(urlreq.Request(
                base + "/console/action",
                data=json.dumps({"verb": "keys_rotate", "args": {"target_caller": "gw_pt_user", "scopes": ["gui", "shell"]}}).encode("utf-8"),
                headers={**host_hdr, "X-Console-Session": sess_tok, "Content-Type": "application/json"},
                method="POST",
            )) as r_rot:
                self.assertEqual(r_rot.headers.get("Cache-Control"), "no-store")
                rot_body = json.loads(r_rot.read().decode("utf-8"))
                self.assertFalse(rot_body["verified"])
                pt_rot = rot_body["result"].get("plaintext")
                self.assertEqual(pt_rot, self.broker.last_plaintext)
                self.assertNotEqual(pt_rot, pt_cre)
            self.broker.inject_rotate_partial = False

            # 补撤旧 key 以便后续操作
            self.store.revoke(key_id=rot_body["result"]["pending_key_ids"][0])

            # 32: X-API-Key 走 /console/action、/call 动词入口、以及 dispatch_gateway_verb 均无 plaintext
            with urlreq.urlopen(urlreq.Request(
                base + "/console/action",
                data=json.dumps({"verb": "keys_create", "args": {"target_caller": "gw_api_user", "scopes": ["gui"]}}).encode("utf-8"),
                headers={**host_hdr, "X-API-Key": self.mgr_key, "Content-Type": "application/json"},
                method="POST",
            )) as r_api_act:
                api_act_body = json.loads(r_api_act.read().decode("utf-8"))
                self.assertTrue(api_act_body["ok"])
                self.assertNotIn("plaintext", api_act_body["result"])

            with urlreq.urlopen(urlreq.Request(
                base + "/call",
                data=json.dumps({"verb": "keys_create", "args": {"target_caller": "gw_call_user", "scopes": ["gui"]}}).encode("utf-8"),
                headers={"X-API-Key": self.mgr_key, "Content-Type": "application/json"},
                method="POST",
            )) as r_call_ep:
                call_body = json.loads(r_call_ep.read().decode("utf-8"))
                self.assertTrue(call_body["ok"])
                self.assertNotIn("plaintext", call_body["result"])

            # 33: 事后 /console/state、keys_list、网关审计均搜不到明文；revoke/set_scopes/declined/timeout 无 plaintext
            with urlreq.urlopen(urlreq.Request(
                base + "/console/state",
                headers={**host_hdr, "X-Console-Session": sess_tok},
            )) as r_st:
                st_text = r_st.read().decode("utf-8")
                self.assertNotIn(pt_cre, st_text)
                self.assertNotIn(pt_rot, st_text)

            r_list = self._call("keys_list", {})
            self.assertNotIn(pt_cre, json.dumps(r_list))
            self.assertNotIn(pt_rot, json.dumps(r_list))
            audit_raw = self.audit_path.read_text(encoding="utf-8")
            self.assertNotIn(pt_cre, audit_raw)
            self.assertNotIn(pt_rot, audit_raw)

            with urlreq.urlopen(urlreq.Request(
                base + "/console/action",
                data=json.dumps({
                    "verb": "keys_set_scopes",
                    "args": {"key_id": rot_body["result"]["key_id"], "scopes": ["gui"], "expected_scopes": ["gui", "shell"]},
                }).encode("utf-8"),
                headers={**host_hdr, "X-Console-Session": sess_tok, "Content-Type": "application/json"},
                method="POST",
            )) as r_ss:
                self.assertNotIn("plaintext", json.loads(r_ss.read().decode("utf-8"))["result"])

            with urlreq.urlopen(urlreq.Request(
                base + "/console/action",
                data=json.dumps({"verb": "keys_revoke", "args": {"key_id": rot_body["result"]["key_id"]}}).encode("utf-8"),
                headers={**host_hdr, "X-Console-Session": sess_tok, "Content-Type": "application/json"},
                method="POST",
            )) as r_rev:
                self.assertNotIn("plaintext", json.loads(r_rev.read().decode("utf-8"))["result"])

            # 补齐 declined / timeout / unknown 三种情况无 plaintext 断言
            for mode in ("declined", "timeout"):
                self.broker.confirm_mode = mode
                with urlreq.urlopen(urlreq.Request(
                    base + "/console/action",
                    data=json.dumps({"verb": "keys_create", "args": {"target_caller": f"gw_{mode}_u", "scopes": ["gui"]}}).encode("utf-8"),
                    headers={**host_hdr, "X-Console-Session": sess_tok, "Content-Type": "application/json"},
                    method="POST",
                )) as r_fail:
                    fail_body = json.loads(r_fail.read().decode("utf-8"))
                    self.assertFalse(fail_body["ok"])
                    self.assertNotIn("plaintext", fail_body["result"])
            self.broker.confirm_mode = "confirmed"

            class _TimeoutBroker:
                available = True

                def keys_create(self, **kwargs: Any) -> dict[str, Any]:
                    raise BrokerError("timeout", "caller timed out")

            dvhttp._ELEV = _TimeoutBroker()
            with urlreq.urlopen(urlreq.Request(
                base + "/console/action",
                data=json.dumps({"verb": "keys_create", "args": {"target_caller": "gw_unk_u", "scopes": ["gui"]}}).encode("utf-8"),
                headers={**host_hdr, "X-Console-Session": sess_tok, "Content-Type": "application/json"},
                method="POST",
            )) as r_unk:
                unk_body = json.loads(r_unk.read().decode("utf-8"))
                self.assertFalse(unk_body["ok"])
                self.assertEqual(unk_body["result"].get("status"), "unknown")
                self.assertNotIn("plaintext", unk_body["result"])
        finally:
            srv.shutdown()
            srv.server_close()
            dvhttp._AUTH, dvhttp._GUARD, dvhttp._GATEWAY_AUDIT, dvhttp._CONSOLE_SESSIONS, dvhttp._CONSOLE_THROTTLE, dvhttp._ELEV = (
                orig_auth, orig_guard, orig_audit, orig_sess, orig_thr, orig_elev,
            )


if __name__ == "__main__":
    unittest.main()
