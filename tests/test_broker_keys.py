"""《代码执行表：broker 管理操作》v4（BK-001 ~ BK-013）隔离测试套件。"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path
from typing import Any

from dv import auth as dvauth
from dv import broker_dialog as dvdialog
from dv.broker_client import InheritedBrokerClient
from dv.broker_transport import close_handle, create_duplex_pipes
from dv.elevated_broker import BrokerServer
from dv.receipt import CONTRACT_VERSION


class BrokerKeysTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.keys_path = self.root / "api-keys.json"
        self.audit_path = self.root / "audit-elevated.jsonl"
        self.store = dvauth.KeyStore(self.keys_path)
        self.mgr_key, self.mgr_entry = self.store.create("owner_mgr", ["gui", "shell"])
        self.store.set_manager("owner_mgr", True)
        self.alice_key, self.alice_entry = self.store.create("alice", ["gui"])
        self.dialog_calls: list[dict[str, Any]] = []
        self.plaintext_shown: list[dict[str, Any]] = []
        self.dialog_outcome = "confirmed"

        def fake_dialog(**kwargs: Any) -> dvdialog.DialogResult:
            self.dialog_calls.append(kwargs)
            dl = dvdialog.clamp_dialog_deadline(kwargs.get("dialog_deadline_s"), kwargs.get("caller_timeout_s"))
            return dvdialog.DialogResult(confirm=self.dialog_outcome, deadline_s=dl, surface="test_mock")

        def fake_plaintext(**kwargs: Any) -> None:
            self.plaintext_shown.append(kwargs)

        self.server = BrokerServer(
            0,
            0,
            audit_path=self.audit_path,
            keys_path=self.keys_path,
            dialog_fn=fake_dialog,
            plaintext_fn=fake_plaintext,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_bk001_dispatch_and_unknown_op(self) -> None:
        r_bad = self.server.dispatch({"protocol": 2, "op": "keys_nope", "caller": "owner_mgr", "request_id": "r1"})
        self.assertFalse(r_bad["ok"])
        self.assertEqual(r_bad["error"]["code"], "invalid_args")

        r_ping = self.server.dispatch({"protocol": 2, "op": "ping", "caller": "gateway", "request_id": "r2"})
        self.assertTrue(r_ping["ok"])

    def test_bk002_create_success_declined_timeout_and_f2(self) -> None:
        # F2: 未定义字段（如 confirm=True）拒绝且不弹框
        r_f2 = self.server.dispatch({
            "protocol": 2, "op": "keys_create", "caller": "owner_mgr", "request_id": "r_f2",
            "target_caller": "bob", "scopes": ["gui"], "confirm": True,
        })
        self.assertFalse(r_f2["ok"])
        self.assertEqual(r_f2["error"]["code"], "invalid_args")
        self.assertEqual(len(self.dialog_calls), 0)

        # declined -> denied + not-executed
        self.dialog_outcome = "declined"
        r_dec = self.server.dispatch({
            "protocol": 2, "op": "keys_create", "caller": "owner_mgr", "request_id": "r_dec",
            "target_caller": "bob", "scopes": ["gui"],
        })
        self.assertFalse(r_dec["ok"])
        self.assertEqual(r_dec["error"]["code"], "denied")
        self.assertEqual(r_dec["result"]["status"], "not-executed")

        # timeout -> timeout + not-executed
        self.dialog_outcome = "timeout"
        r_to = self.server.dispatch({
            "protocol": 2, "op": "keys_create", "caller": "owner_mgr", "request_id": "r_to",
            "target_caller": "bob", "scopes": ["gui"],
        })
        self.assertFalse(r_to["ok"])
        self.assertEqual(r_to["error"]["code"], "timeout")
        self.assertEqual(r_to["result"]["status"], "not-executed")

        # confirmed -> success, no plaintext in receipt or audit, plaintext shown once
        self.dialog_outcome = "confirmed"
        r_ok = self.server.dispatch({
            "protocol": 2, "op": "keys_create", "caller": "owner_mgr", "request_id": "r_ok",
            "target_caller": "bob", "scopes": ["gui", "shell"], "note": "test",
        })
        self.assertTrue(r_ok["ok"])
        self.assertTrue(r_ok["verified"])
        self.assertEqual(r_ok["contract_version"], CONTRACT_VERSION)
        self.assertEqual(r_ok["result"]["status"], "success")
        self.assertEqual(len(self.plaintext_shown), 1)
        pt = self.plaintext_shown[0]["plaintext"]
        self.assertEqual(r_ok["result"].get("plaintext"), pt)
        self.assertNotIn(pt, json.dumps(r_ok["checks"], ensure_ascii=False))
        self.assertNotIn(pt, json.dumps(r_ok["observed"], ensure_ascii=False))
        self.assertNotIn(pt, self.audit_path.read_text(encoding="utf-8"))

    def test_bk003_revoke_g1_reload_and_sn(self) -> None:
        # G1: key_id 属 alice、target_caller 写 owner_mgr → invalid_args, 不弹框
        r_g1 = self.server.dispatch({
            "protocol": 2, "op": "keys_revoke", "caller": "owner_mgr", "request_id": "r_g1",
            "key_id": self.alice_entry["id"], "target_caller": "owner_mgr",
        })
        self.assertFalse(r_g1["ok"])
        self.assertEqual(r_g1["error"]["code"], "invalid_args")
        self.assertEqual(len(self.dialog_calls), 0)

        # reload 超时 → success + verified=False + checks[0].kind == "reload"
        self.server._reload_check_fn = lambda ids: False
        r_rel = self.server.dispatch({
            "protocol": 2, "op": "keys_revoke", "caller": "owner_mgr", "request_id": "r_rel",
            "key_id": self.alice_entry["id"],
        })
        self.assertTrue(r_rel["ok"])
        self.assertFalse(r_rel["verified"])
        self.assertEqual(r_rel["checks"][0]["kind"], "reload")
        self.assertFalse(r_rel["checks"][0]["pass"])

    def test_bk004_rotate_s9_r016_and_audit_fields(self) -> None:
        # S9: 没有活 key 调 rotate → invalid_args
        r_s9 = self.server.dispatch({
            "protocol": 2, "op": "keys_rotate", "caller": "owner_mgr", "request_id": "r_s9",
            "target_caller": "nobody", "scopes": ["gui"],
        })
        self.assertFalse(r_s9["ok"])
        self.assertEqual(r_s9["error"]["code"], "invalid_args")

        # F2: keys_rotate 带 key_id 被拒
        r_f2 = self.server.dispatch({
            "protocol": 2, "op": "keys_rotate", "caller": "owner_mgr", "request_id": "r_rot_f2",
            "target_caller": "alice", "scopes": ["gui"], "key_id": self.alice_entry["id"],
        })
        self.assertFalse(r_f2["ok"])
        self.assertEqual(r_f2["error"]["code"], "invalid_args")

        # R-016: 注入撤旧失败 → 半完成 + 审计带 revoked_key_ids/pending_key_ids/full_access_carried
        self.store.set_full_access(self.alice_entry["id"], True)
        self.server.inject_revoke_fail = True
        r_half = self.server.dispatch({
            "protocol": 2, "op": "keys_rotate", "caller": "owner_mgr", "request_id": "r_half",
            "target_caller": "alice", "scopes": ["gui"],
        })
        self.assertTrue(r_half["ok"])
        self.assertFalse(r_half["verified"])
        self.assertEqual(r_half["result"]["pending_key_ids"], [self.alice_entry["id"]])
        self.assertTrue(r_half["result"]["full_access_carried"])
        self.assertEqual(r_half["checks"][1]["kind"], f"revoke:{self.alice_entry['id']}")
        self.assertFalse(r_half["checks"][1]["pass"])

        audit_lines = [json.loads(line) for line in self.audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        last_audit = audit_lines[-1]
        self.assertIn("revoked_key_ids", last_audit)
        self.assertIn("pending_key_ids", last_audit)
        self.assertTrue(last_audit["full_access_carried"])

    def test_bk005_dialog_m1_f1_sq_and_sp_isolation(self) -> None:
        # M1: 默认 150, 上限 min(170, caller_timeout_s - 10), 下限 30, <40 拒绝
        self.assertEqual(dvdialog.clamp_dialog_deadline(None, None), 150)
        self.assertEqual(dvdialog.clamp_dialog_deadline(160, 170), 160)
        self.assertEqual(dvdialog.clamp_dialog_deadline(170, 170), 160)
        self.assertEqual(dvdialog.clamp_dialog_deadline(5, 180), 30)
        with self.assertRaises(ValueError):
            dvdialog.clamp_dialog_deadline(30, 39)

        # F1: 正文由 broker 按实际参数生成
        body = dvdialog.build_dialog_body(
            op="keys_rotate", target_caller="alice", scopes=["gui", "shell"],
            key_ids=[self.alice_entry["id"]], full_access_carry=True,
        )
        self.assertIn("keys_rotate", body)
        self.assertIn("alice", body)
        self.assertIn("gui, shell", body)
        self.assertIn("转移满权：是", body)

        # S-q: show_plaintext_once 不触碰剪贴板
        with unittest.mock.patch("dv.broker_dialog._run_wts_send_message") as m_desk:
            dvdialog.show_plaintext_once(op="keys_create", target_caller="bob", key_id="k_1", plaintext="dv_secret_xyz")
            m_desk.assert_called_once()
            self.assertIn("dv_secret_xyz", m_desk.call_args.args[1])

    def test_bk010_bk012_audit_unwritable_and_c1_stale_ref(self) -> None:
        # BK-012: 审计不可写 → not-executed + provider_unavailable，不弹框
        block_file = self.root / "blocked"
        block_file.write_text("x", encoding="utf-8")
        srv_bad = BrokerServer(0, 0, audit_path=block_file / "audit.jsonl", keys_path=self.keys_path, dialog_fn=self.server._dialog_fn)
        r_aud = srv_bad.dispatch({
            "protocol": 2, "op": "keys_create", "caller": "owner_mgr", "request_id": "r_aud",
            "target_caller": "bob", "scopes": ["gui"],
        })
        self.assertFalse(r_aud["ok"])
        self.assertEqual(r_aud["error"]["code"], "provider_unavailable")
        self.assertEqual(r_aud["result"]["status"], "not-executed")
        self.assertEqual(len(self.dialog_calls), 0)

        # C1 (stale_ref): 弹框开着时，外部 dv-keys 撤旧建新，再点确认 → not-executed + stale_ref
        def stale_dialog(**kwargs: Any) -> dvdialog.DialogResult:
            # 模拟弹框期间外部修改了 alice 的 key
            self.store.revoke(key_id=self.alice_entry["id"])
            self.store.create("alice", ["gui"])
            return dvdialog.DialogResult(confirm="confirmed", deadline_s=150, surface="test_mock")

        self.server._dialog_fn = stale_dialog
        r_stale = self.server.dispatch({
            "protocol": 2, "op": "keys_rotate", "caller": "owner_mgr", "request_id": "r_stale",
            "target_caller": "alice", "scopes": ["gui", "shell"],
        })
        self.assertFalse(r_stale["ok"])
        self.assertEqual(r_stale["error"]["code"], "stale_ref")
        self.assertEqual(r_stale["result"]["status"], "not-executed")
        self.assertEqual(len(self.store.get_active_keys("alice")), 1)

    def test_bk011_receipt_write_failed_example3(self) -> None:
        def fail_persist(rec: dict[str, Any]) -> None:
            raise OSError("disk full")

        self.server._receipt_persist_fn = fail_persist
        r = self.server.dispatch({
            "protocol": 2, "op": "keys_create", "caller": "owner_mgr", "request_id": "r_rec_fail",
            "target_caller": "carol", "scopes": ["gui"],
        })
        self.assertTrue(r["ok"])
        self.assertFalse(r["verified"])
        self.assertEqual(r["result"]["status"], "success")
        self.assertEqual(r["result"]["receipt"], "failed")
        self.assertEqual(r["checks"][1]["kind"], "receipt")
        self.assertFalse(r["checks"][1]["pass"])

    def test_c2_and_real_pipe_end_to_end(self) -> None:
        # C2: 确认测试树运行期间不会触碰生产库（若存在则验证 mtime/hash 不变）
        prod_path = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "desktop-verbs" / "api-keys.json"
        before_stat = (prod_path.stat().st_mtime, hashlib.sha256(prod_path.read_bytes()).hexdigest()) if prod_path.exists() else None

        # 真实匿名管道（client -> BrokerServer）端到端测试
        broker_read, gateway_write, gateway_read, broker_write = create_duplex_pipes()
        srv = BrokerServer(
            broker_read, broker_write,
            audit_path=self.audit_path,
            keys_path=self.keys_path,
            dialog_fn=self.server._dialog_fn,
            plaintext_fn=self.server._plaintext_fn,
        )
        client = InheritedBrokerClient(read_handle=gateway_read, write_handle=gateway_write)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            resp = client.keys_create(caller="owner_mgr", target_caller="pipe_user", scopes=["gui"])
            self.assertTrue(resp["ok"])
            self.assertTrue(resp["verified"])
            self.assertEqual(resp["result"]["status"], "success")
            self.store.reload()
            self.assertEqual(len(self.store.get_active_keys("pipe_user")), 1)
        finally:
            srv.stop()
            client.close()
            close_handle(broker_read)
            close_handle(broker_write)
            th.join(timeout=2.0)

        if before_stat is not None:
            after_stat = (prod_path.stat().st_mtime, hashlib.sha256(prod_path.read_bytes()).hexdigest())
            self.assertEqual(before_stat, after_stat)

    def test_bk013_12_a6_revoke_full_access_and_recreate(self) -> None:
        self.store.set_full_access(self.alice_entry["id"], True)
        r_rev = self.server.dispatch({
            "protocol": 2, "op": "keys_revoke", "caller": "owner_mgr", "request_id": "r_a6_rev",
            "key_id": self.alice_entry["id"],
        })
        self.assertTrue(r_rev["ok"])
        r_cre = self.server.dispatch({
            "protocol": 2, "op": "keys_create", "caller": "owner_mgr", "request_id": "r_a6_cre",
            "target_caller": "alice", "scopes": ["gui"],
        })
        self.assertTrue(r_cre["ok"])
        self.store.reload()
        new_id = r_cre["result"]["key_id"]
        self.assertFalse(self.store.key_by_id(new_id)["full_access"])

    def test_bk013_15_a13_timeout_no_change_and_deadline_margin(self) -> None:
        # 构造保证：dialog_deadline_s <= caller_timeout_s - 10 < caller_timeout_s - 3
        for c_to in (40, 170, 180):
            dl = dvdialog.clamp_dialog_deadline(170, c_to)
            self.assertLessEqual(dl, c_to - 10)
            self.assertLess(dl, c_to - 3)
        # 对话框超时后不执行，key 库不变
        before = self.keys_path.read_bytes()
        self.dialog_outcome = "timeout"
        r = self.server.dispatch({
            "protocol": 2, "op": "keys_revoke", "caller": "owner_mgr", "request_id": "r_a13",
            "key_id": self.alice_entry["id"], "caller_timeout_s": 170,
        })
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "timeout")
        self.assertEqual(r["result"]["status"], "not-executed")
        self.assertEqual(self.keys_path.read_bytes(), before)

    def test_bk013_16_h4_b3_concurrent_rotate_and_create(self) -> None:
        results: dict[str, Any] = {}
        barrier = threading.Barrier(2)

        def run_broker_rotate() -> None:
            barrier.wait(timeout=2.0)
            results["broker"] = self.server.dispatch({
                "protocol": 2, "op": "keys_rotate", "caller": "owner_mgr", "request_id": "r_h4_rot",
                "target_caller": "alice", "scopes": ["gui", "shell"],
            })

        def run_cli_create() -> None:
            cli_store = dvauth.KeyStore(self.keys_path)
            barrier.wait(timeout=2.0)
            try:
                _, entry = cli_store.create("alice", ["gui"])
                results["cli"] = {"ok": True, "id": entry["id"]}
            except dvauth.KeyStoreError as exc:
                results["cli"] = {"ok": False, "code": exc.code}

        t1 = threading.Thread(target=run_broker_rotate)
        t2 = threading.Thread(target=run_cli_create)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        self.assertTrue(results["broker"]["ok"])
        self.assertFalse(results["cli"]["ok"])
        self.assertIn(results["cli"]["code"], {"busy", "invalid_args"})
        self.store.reload()
        self.assertEqual(len(self.store.get_active_keys("alice")), 1)

    def test_bk013_17_sn_three_active_keys_internal_error(self) -> None:
        raw = json.loads(self.keys_path.read_text(encoding="utf-8"))
        for i in range(2):
            raw["keys"].append({
                "id": f"k_sn{i}",
                "caller": "alice",
                "scopes": ["gui"],
                "hash": f"deadbeef{i}",
                "created": "2026-11-27T00:00:00",
                "note": "",
                "revoked": False,
                "full_access": False,
            })
        self.keys_path.write_text(json.dumps(raw), encoding="utf-8")
        before = self.keys_path.read_bytes()

        for op, extra in [
            ("keys_create", {"target_caller": "alice", "scopes": ["gui"]}),
            ("keys_rotate", {"target_caller": "alice", "scopes": ["gui"]}),
            ("keys_revoke", {"target_caller": "alice"}),
        ]:
            r = self.server.dispatch({"protocol": 2, "op": op, "caller": "owner_mgr", "request_id": f"r_sn_{op}", **extra})
            self.assertFalse(r["ok"])
            self.assertEqual(r["error"]["code"], "internal_error")
            self.assertEqual(self.keys_path.read_bytes(), before)

    def test_bk013_18_b4_replace_busy_and_rotate_half_complete(self) -> None:
        store = self.server._get_store()
        assert store is not None
        orig_replace = store._replace_fn

        def always_locked(src: Path, dst: Path) -> None:
            raise PermissionError(5, "Access is denied")

        store._replace_fn = always_locked
        before = self.keys_path.read_bytes()
        r_cre = self.server.dispatch({
            "protocol": 2, "op": "keys_create", "caller": "owner_mgr", "request_id": "r_b4_cre",
            "target_caller": "b4_user", "scopes": ["gui"],
        })
        self.assertFalse(r_cre["ok"])
        self.assertEqual(r_cre["error"]["code"], "busy")
        self.assertEqual(r_cre["result"]["status"], "not-executed")
        self.assertEqual(self.keys_path.read_bytes(), before)

        # rotate 撤旧那步撞上 B4 拒绝访问 → 按 R-016 半完成报
        calls = {"n": 0}

        def fail_second_replace(src: Path, dst: Path) -> None:
            calls["n"] += 1
            if calls["n"] >= 2:
                raise PermissionError(5, "Access is denied")
            orig_replace(src, dst)

        store._replace_fn = fail_second_replace
        r_rot = self.server.dispatch({
            "protocol": 2, "op": "keys_rotate", "caller": "owner_mgr", "request_id": "r_b4_rot",
            "target_caller": "alice", "scopes": ["gui", "shell"],
        })
        self.assertTrue(r_rot["ok"])
        self.assertFalse(r_rot["verified"])
        self.assertEqual(r_rot["result"]["status"], "success")
        self.assertEqual(r_rot["result"]["pending_key_ids"], [self.alice_entry["id"]])
        self.assertEqual(r_rot["checks"][1]["kind"], f"revoke:{self.alice_entry['id']}")
        self.assertFalse(r_rot["checks"][1]["pass"])
        store._replace_fn = orig_replace

    def test_bk013_22_e1_same_second_create_rotate_and_recover(self) -> None:
        with unittest.mock.patch("dv.auth.time.strftime", return_value="2026-11-27T12:00:00"):
            r_cre = self.server.dispatch({
                "protocol": 2, "op": "keys_create", "caller": "owner_mgr", "request_id": "r_e1_cre",
                "target_caller": "e1_user", "scopes": ["gui"],
            })
            self.assertTrue(r_cre["ok"])
            old_id = r_cre["result"]["key_id"]

            self.server.inject_revoke_fail = True
            r_rot = self.server.dispatch({
                "protocol": 2, "op": "keys_rotate", "caller": "owner_mgr", "request_id": "r_e1_rot",
                "target_caller": "e1_user", "scopes": ["gui", "shell"],
            })
            self.assertTrue(r_rot["ok"])
            self.assertFalse(r_rot["verified"])
            self.assertEqual(r_rot["result"]["pending_key_ids"], [old_id])
            new_id = r_rot["result"]["key_id"]

        self.server.inject_revoke_fail = False
        self.store.reload()
        active = self.store.get_active_keys("e1_user")
        self.assertEqual([k["id"] for k in active], [old_id, new_id])
        self.assertEqual(active[0]["created"], active[1]["created"])

        r_rev = self.server.dispatch({
            "protocol": 2, "op": "keys_revoke", "caller": "owner_mgr", "request_id": "r_e1_rev",
            "key_id": old_id,
        })
        self.assertTrue(r_rev["ok"])
        self.store.reload()
        final_active = self.store.get_active_keys("e1_user")
        self.assertEqual([k["id"] for k in final_active], [new_id])

    def test_bk013_23_set_scopes_normal_and_b1_admin_before(self) -> None:
        # 23: 正常修改 scopes（含 B1：改前含 admin 时照常允许，scopes_before 原样列出且排在固定顺序之后）
        before_hash = self.store.key_by_id(self.alice_entry["id"])["hash"]  # type: ignore[index]
        r1 = self.server.dispatch({
            "protocol": 2, "op": "keys_set_scopes", "caller": "owner_mgr", "request_id": "r_ss_ok",
            "key_id": self.alice_entry["id"],
            "scopes": ["shell:elevated", "gui"],
            "expected_scopes": ["gui"],
        })
        self.assertTrue(r1["ok"])
        self.assertTrue(r1["verified"])
        self.assertEqual([c["kind"] for c in r1["checks"]], ["readback", f"scopes:{self.alice_entry['id']}", "reload"])
        self.assertEqual(r1["result"]["scopes_before"], ["gui"])
        self.assertEqual(r1["result"]["scopes_after"], ["gui", "shell:elevated"])
        self.store.reload()
        rec = self.store.key_by_id(self.alice_entry["id"])
        assert rec is not None
        self.assertEqual(rec["scopes"], ["gui", "shell:elevated"])
        self.assertEqual(rec["hash"], before_hash)
        self.assertEqual(rec["caller"], "alice")

        # 审计带 scopes_before 与 scopes_after
        audit_lines = [json.loads(line) for line in self.audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        ss_audit = [a for a in audit_lines if a.get("request_id") == "r_ss_ok"][0]
        self.assertEqual(ss_audit["scopes_before"], ["gui"])
        self.assertEqual(ss_audit["scopes_after"], ["gui", "shell:elevated"])

        # B1: 改前含 admin 的 key 照常允许改，scopes_before 原样列出（admin 排在固定顺序之后）
        _, admin_entry = self.store.create("admin_holder", ["admin", "gui"], execution_only=False)
        r_b1 = self.server.dispatch({
            "protocol": 2, "op": "keys_set_scopes", "caller": "owner_mgr", "request_id": "r_ss_b1",
            "key_id": admin_entry["id"],
            "scopes": ["gui", "shell"],
            "expected_scopes": ["admin", "gui"],
        })
        self.assertTrue(r_b1["ok"])
        self.assertEqual(r_b1["result"]["scopes_before"], ["gui", "admin"])
        self.assertEqual(r_b1["result"]["scopes_after"], ["gui", "shell"])

    def test_bk013_24_25_29_set_scopes_boundaries(self) -> None:
        kid = self.alice_entry["id"]
        # 24: 四种边界 + 25: 写 admin + 29: 重复词
        cases = [
            (["gui"], "新旧相同"),
            (["gui", "bogus_scope"], "未定义权限词"),
            ([], "空 scopes"),
            (["gui", "admin"], "写 admin"),
            (["gui", "gui"], "重复词"),
        ]
        for idx, (bad_scopes, label) in enumerate(cases):
            r = self.server.dispatch({
                "protocol": 2, "op": "keys_set_scopes", "caller": "owner_mgr", "request_id": f"r_ss_b_{idx}",
                "key_id": kid,
                "scopes": bad_scopes,
                "expected_scopes": ["gui"],
            })
            self.assertFalse(r["ok"], label)
            self.assertEqual(r["error"]["code"], "invalid_args", label)
            self.assertEqual(len(self.dialog_calls), 0, label)

        # 已吊销 key
        self.store.revoke(key_id=kid)
        r_revoked = self.server.dispatch({
            "protocol": 2, "op": "keys_set_scopes", "caller": "owner_mgr", "request_id": "r_ss_revoked",
            "key_id": kid,
            "scopes": ["gui", "shell"],
            "expected_scopes": ["gui"],
        })
        self.assertFalse(r_revoked["ok"])
        self.assertEqual(r_revoked["error"]["code"], "invalid_args")
        self.assertEqual(len(self.dialog_calls), 0)

    def test_bk013_26_set_scopes_snapshot_and_stale_ref(self) -> None:
        kid = self.alice_entry["id"]
        # S-l: 弹框前 expected_scopes 不等 -> 直接 stale_ref，不弹框
        r_pre = self.server.dispatch({
            "protocol": 2, "op": "keys_set_scopes", "caller": "owner_mgr", "request_id": "r_ss_pre",
            "key_id": kid,
            "scopes": ["gui", "shell"],
            "expected_scopes": ["shell"],
        })
        self.assertFalse(r_pre["ok"])
        self.assertEqual(r_pre["error"]["code"], "stale_ref")
        self.assertEqual(r_pre["result"]["status"], "not-executed")
        self.assertEqual(len(self.dialog_calls), 0)

        # C1: 对话框开着时库里集合已变 -> 锁内核对报 stale_ref
        orig_dialog = self.server._dialog_fn

        def _mutate_during_dialog(**kwargs: Any) -> dvdialog.DialogResult:
            self.dialog_calls.append(kwargs)
            self.store.set_scopes(kid, ["shell"], expected_scopes=["gui"])
            return dvdialog.DialogResult(confirm="confirmed", deadline_s=150)

        self.server._dialog_fn = _mutate_during_dialog
        r_mid = self.server.dispatch({
            "protocol": 2, "op": "keys_set_scopes", "caller": "owner_mgr", "request_id": "r_ss_mid",
            "key_id": kid,
            "scopes": ["gui", "shell"],
            "expected_scopes": ["gui"],
        })
        self.assertFalse(r_mid["ok"])
        self.assertEqual(r_mid["error"]["code"], "stale_ref")
        self.assertEqual(r_mid["result"]["status"], "not-executed")

        # ② 顺序不同、集合相同 -> 正常执行，写库按固定顺序存
        self.server._dialog_fn = orig_dialog
        r_ord = self.server.dispatch({
            "protocol": 2, "op": "keys_set_scopes", "caller": "owner_mgr", "request_id": "r_ss_ord",
            "key_id": kid,
            "scopes": ["shell:elevated", "gui"],
            "expected_scopes": ["shell"],
        })
        self.assertTrue(r_ord["ok"])
        self.store.reload()
        rec = self.store.key_by_id(kid)
        assert rec is not None
        self.assertEqual(rec["scopes"], ["gui", "shell:elevated"])

    def test_bk013_27_set_scopes_reload_timeout(self) -> None:
        self.server._reload_check_fn = lambda kids: False
        r = self.server.dispatch({
            "protocol": 2, "op": "keys_set_scopes", "caller": "owner_mgr", "request_id": "r_ss_rto",
            "key_id": self.alice_entry["id"],
            "scopes": ["gui", "shell"],
            "expected_scopes": ["gui"],
        })
        self.assertTrue(r["ok"])
        self.assertFalse(r["verified"])
        self.assertEqual(r["checks"][2]["kind"], "reload")
        self.assertFalse(r["checks"][2]["pass"])
        self.assertEqual(r["checks"][2]["actual"], "not yet enforced after 5s")

    def test_bk013_28_reserved_caller_names(self) -> None:
        for idx, bad_name in enumerate(["console", "console:owner"]):
            r = self.server.dispatch({
                "protocol": 2, "op": "keys_create", "caller": "owner_mgr", "request_id": f"r_res_{idx}",
                "target_caller": bad_name,
                "scopes": ["gui"],
            })
            self.assertFalse(r["ok"])
            self.assertEqual(r["error"]["code"], "invalid_args")
            self.assertEqual(len(self.dialog_calls), 0)

        r_ok = self.server.dispatch({
            "protocol": 2, "op": "keys_create", "caller": "owner_mgr", "request_id": "r_res_ok",
            "target_caller": "console2",
            "scopes": ["gui"],
        })
        self.assertTrue(r_ok["ok"])

    def test_bk013_30_plaintext_return_and_persisted_receipt_clean(self) -> None:
        persisted: list[dict[str, Any]] = []
        self.server._receipt_persist_fn = lambda rec: persisted.append(json.loads(json.dumps(rec)))

        # keys_create 成功带 result.plaintext，落盘收据与审计搜不到
        r_cre = self.server.dispatch({
            "protocol": 2, "op": "keys_create", "caller": "owner_mgr", "request_id": "r_pt_cre",
            "target_caller": "pt_user", "scopes": ["gui"],
        })
        self.assertTrue(r_cre["ok"])
        pt_cre = r_cre["result"].get("plaintext")
        self.assertTrue(isinstance(pt_cre, str) and len(pt_cre) > 10)
        self.store.reload()
        self.assertIsNotNone(self.store.authenticate(pt_cre))
        self.assertNotIn(pt_cre, json.dumps(persisted))
        self.assertNotIn(pt_cre, self.audit_path.read_text(encoding="utf-8"))

        # keys_rotate（含半完成）带 result.plaintext，落盘收据与审计搜不到
        self.server.inject_revoke_fail = True
        r_rot = self.server.dispatch({
            "protocol": 2, "op": "keys_rotate", "caller": "owner_mgr", "request_id": "r_pt_rot",
            "target_caller": "pt_user", "scopes": ["gui", "shell"],
        })
        self.assertTrue(r_rot["ok"])
        self.assertFalse(r_rot["verified"])
        pt_rot = r_rot["result"].get("plaintext")
        self.assertTrue(isinstance(pt_rot, str) and pt_rot != pt_cre)
        self.assertNotIn(pt_rot, json.dumps(persisted))
        self.assertNotIn(pt_rot, self.audit_path.read_text(encoding="utf-8"))
        self.server.inject_revoke_fail = False

        # keys_set_scopes / keys_revoke / declined / timeout 均不带 plaintext
        r_ss = self.server.dispatch({
            "protocol": 2, "op": "keys_set_scopes", "caller": "owner_mgr", "request_id": "r_pt_ss",
            "key_id": r_rot["result"]["key_id"],
            "scopes": ["gui"],
            "expected_scopes": ["gui", "shell"],
        })
        self.assertTrue(r_ss["ok"])
        self.assertNotIn("plaintext", r_ss["result"])

        r_rev = self.server.dispatch({
            "protocol": 2, "op": "keys_revoke", "caller": "owner_mgr", "request_id": "r_pt_rev",
            "key_id": r_rot["result"]["key_id"],
        })
        self.assertTrue(r_rev["ok"])
        self.assertNotIn("plaintext", r_rev["result"])

        self.dialog_outcome = "declined"
        r_dec = self.server.dispatch({
            "protocol": 2, "op": "keys_create", "caller": "owner_mgr", "request_id": "r_pt_dec",
            "target_caller": "pt_dec", "scopes": ["gui"],
        })
        self.assertFalse(r_dec["ok"])
        self.assertNotIn("plaintext", r_dec["result"])

    def test_bk013_31_set_scopes_k4_timeout_budget(self) -> None:
        # 断言 InheritedBrokerClient.call 对 keys_set_scopes 使用 caller_timeout_s - 3
        c_read, c_write = 0, 0
        client = InheritedBrokerClient(1, 2)
        seen_timeouts: list[float] = []
        orig_event_cls = threading.Event

        class _SpyEvent(orig_event_cls):  # type: ignore[misc,valid-type]
            def wait(self, timeout: float | None = None) -> bool:
                if timeout is not None:
                    seen_timeouts.append(timeout)
                return super().wait(timeout)

        def _fake_read_frame(_h: int) -> dict[str, Any]:
            return {"ok": True, "request_id": "req_k4_ss", "op": "keys_set_scopes", "result": {"status": "success"}}

        with (
            unittest.mock.patch("dv.broker_client.write_frame"),
            unittest.mock.patch("dv.broker_client.read_frame", side_effect=_fake_read_frame),
            unittest.mock.patch("dv.broker_client.threading.Event", _SpyEvent),
        ):
            resp = client.keys_set_scopes(
                caller="console",
                key_id="k_1",
                scopes=["gui", "shell"],
                expected_scopes=["gui"],
                caller_timeout_s=180,
                request_id="req_k4_ss",
            )
        self.assertTrue(resp["ok"])
        self.assertEqual(seen_timeouts[0], 177.0)


if __name__ == "__main__":
    unittest.main()
