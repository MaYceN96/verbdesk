"""契约 v0.5（DV-001 ~ DV-013）专项回归测试。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dv.app import App  # noqa: E402
from dv.errors import ERROR_CODES, VerbError  # noqa: E402
from dv.provider import ElementRecord, ProviderResult  # noqa: E402
from dv.providers.fake import FakeProvider  # noqa: E402
from dv.receipt import CONTRACT_VERSION  # noqa: E402
from dv.registry import load_registry  # noqa: E402
from dv.shell import ShellService  # noqa: E402


class TestContractV05Verbs(unittest.TestCase):
    def test_page_download_removed_from_registry(self) -> None:
        reg = load_registry()
        self.assertEqual(len(reg), 73)
        self.assertNotIn("page_download", reg)

    def test_read_text_contains_missing_is_verified_true_found_false(self) -> None:
        fake = FakeProvider(name="ad", capabilities={"screenshot"})
        fake.script["screenshot"] = ProviderResult(ok=True, data={"path": str(ROOT / "README.md")})
        app = App(registry=load_registry(), providers={"ad": fake}, order=["ad"])
        with patch("dv.ocr.find_tesseract", return_value="tesseract"), \
             patch("dv.ocr.languages", return_value=["eng"]), \
             patch("dv.ocr.ocr_image", return_value={"text": "hello world", "elapsed_ms": 5}):
            res = app.call("read_text", screen=0, contains="not_there")
        self.assertTrue(res["ok"])
        self.assertTrue(res["verified"])
        self.assertEqual(res["checks"][0]["kind"], "assert")
        self.assertTrue(res["checks"][0]["pass"])
        self.assertIs(res["result"]["found"], False)
        self.assertEqual(res["contract_version"], CONTRACT_VERSION)

    def test_expand_and_collapse_readback_expanded(self) -> None:
        fake = FakeProvider(name="ad", capabilities={"snapshot", "expand", "collapse", "is"})
        fake.script["snapshot"] = ProviderResult(
            ok=True, elements=[ElementRecord(handle="@s1:e1", role="treeitem", name="Node")]
        )
        fake.script["expand"] = ProviderResult(ok=True, data={})
        fake.script["collapse"] = ProviderResult(ok=True, data={})
        app = App(registry=load_registry(), providers={"ad": fake}, order=["ad"])
        ref = app.call("snapshot", window_id="w-1")["observed"]["refs"][0]["ref"]

        fake.script["is"] = ProviderResult(ok=True, data={"value": True})
        r_exp = app.call("expand", ref=ref)
        self.assertTrue(r_exp["verified"])
        self.assertEqual(r_exp["checks"][0]["kind"], "readback")

        fake.script["is"] = ProviderResult(ok=True, data={"value": False})
        r_col = app.call("collapse", ref=ref)
        self.assertTrue(r_col["verified"])
        self.assertEqual(r_col["checks"][0]["kind"], "readback")

    def test_select_empty_post_state_is_unverifiable(self) -> None:
        fake = FakeProvider(name="ad", capabilities={"snapshot", "select"})
        fake.script["snapshot"] = ProviderResult(
            ok=True, elements=[ElementRecord(handle="@s1:e1", role="combobox", name="Combo")]
        )
        fake.script["select"] = ProviderResult(ok=True, data={"post_state": {"value": ""}})
        app = App(registry=load_registry(), providers={"ad": fake}, order=["ad"])
        ref = app.call("snapshot", window_id="w-1")["observed"]["refs"][0]["ref"]
        r = app.call("select", ref=ref, option="A", value="A")
        self.assertTrue(r["ok"])
        self.assertFalse(r["verified"])
        self.assertEqual(r["checks"], [])
        self.assertEqual(r["extras"]["verify"], "unverifiable")

    def test_frame_tolerance_16px_and_flat_cua_format(self) -> None:
        fake = FakeProvider(name="cua", capabilities={"move_window", "maximize", "restore", "list_windows"})
        app = App(registry=load_registry(), providers={"cua": fake}, order=["cua"])
        # cua 扁平格式，偏差 14px（<=16px 应通过）
        fake.script["move_window"] = ProviderResult(ok=True, data={})
        fake.script["list_windows"] = ProviderResult(
            ok=True, data={"windows": [{"id": "w-1", "x": 493, "y": 205, "width": 774, "height": 600, "maximized": True, "minimized": False}]}
        )
        r_move = app.call("move_window", window_id="w-1", x=500, y=200)
        self.assertTrue(r_move["verified"])
        self.assertEqual(r_move["checks"][0]["kind"], "readback")

        fake_ad = FakeProvider(name="ad", capabilities={"maximize", "restore", "list_windows"})
        fake_ad.script["maximize"] = ProviderResult(ok=True, data={})
        fake_ad.script["list_windows"] = ProviderResult(
            ok=True, data={"value": [{"id": "w-1", "bounds": {"x": 0, "y": 0, "width": 1920, "height": 1080}, "maximized": True, "minimized": False}]}
        )
        app_ad = App(registry=load_registry(), providers={"ad": fake_ad}, order=["ad"])
        r_max = app_ad.call("maximize", window_id="w-1")
        self.assertTrue(r_max["verified"])

    def test_launch_app_new_window_presence_and_window_absent(self) -> None:
        fake = FakeProvider(name="ad", capabilities={"launch_app", "list_windows"})
        app = App(registry=load_registry(), providers={"ad": fake}, order=["ad"])

        # 有新窗口出现
        fake.script["list_windows"] = ProviderResult(ok=True, data={"value": []})
        fake.script["launch_app"] = ProviderResult(ok=True, data={"pid": 1234})

        def _call_with_new_win(verb, args):
            if verb == "launch_app":
                fake.script["list_windows"] = ProviderResult(
                    ok=True, data={"value": [{"id": "w-new", "pid": 1234, "title": "Notepad", "app_name": "notepad.exe"}]}
                )
            return FakeProvider.call(fake, verb, args)

        with patch.object(fake, "call", side_effect=_call_with_new_win):
            r = app.call("launch_app", app="notepad.exe")
        self.assertTrue(r["verified"])
        self.assertEqual(r["checks"][0]["kind"], "presence")
        self.assertEqual(r["result"]["window"]["id"], "w-new")

        # window_absent 场景
        fake2 = FakeProvider(name="ad", capabilities={"launch_app"})
        fake2.script["launch_app"] = ProviderResult(ok=True, data={"pid": 5678, "window_absent": True})
        app2 = App(registry=load_registry(), providers={"ad": fake2}, order=["ad"])
        r2 = app2.call("launch_app", app="svc.exe")
        self.assertTrue(r2["ok"])
        self.assertFalse(r2["verified"])
        self.assertEqual(r2["checks"], [])
        self.assertEqual(r2["result"]["pid"], 5678)

    def test_page_upload_puts_filenames_in_result(self) -> None:
        fake = FakeProvider(name="cua", capabilities={"page_upload"})
        fake.script["page_upload"] = ProviderResult(ok=True, data={"effect": "verified"})
        app = App(registry=load_registry(), providers={"cua": fake}, order=["cua"])
        r = app.call("page_upload", target_id="t1", tab_id="tab1", paths=[r"C:\tmp\demo.mp4"])
        self.assertTrue(r["verified"])
        self.assertEqual(r["checks"][0]["kind"], "readback")
        self.assertEqual(r["result"]["files"], ["demo.mp4"])

    def test_page_pointer_splits_checks_by_action(self) -> None:
        fake = FakeProvider(name="cua", capabilities={"page_pointer"})
        fake.script["page_pointer"] = ProviderResult(ok=True, data={"effect": "verified"})
        app = App(registry=load_registry(), providers={"cua": fake}, order=["cua"])

        r_hover = app.call("page_pointer", target_id="t1", tab_id="tab1", action="hover", x=10, y=10)
        self.assertEqual(r_hover["checks"], [])
        self.assertFalse(r_hover["verified"])

        r_wheel = app.call("page_pointer", target_id="t1", tab_id="tab1", action="wheel", delta_y=120)
        self.assertTrue(r_wheel["verified"])
        self.assertEqual(r_wheel["checks"][0]["kind"], "presence")

        r_drag = app.call("page_pointer", target_id="t1", tab_id="tab1", action="drag", x=1, y=2, to_x=3, to_y=4)
        self.assertTrue(r_drag["verified"])
        self.assertEqual(r_drag["checks"][0]["kind"], "snapshot_diff")

    def test_select_reads_is_selected_property(self) -> None:
        fake = FakeProvider(name="ad", capabilities={"snapshot", "select", "is"})
        fake.script["snapshot"] = ProviderResult(
            ok=True, elements=[ElementRecord(handle="@s1:e1", role="radiobutton", name="OptA")]
        )
        fake.script["select"] = ProviderResult(ok=True, data={})
        fake.script["is"] = ProviderResult(ok=True, data={"value": True})
        app = App(registry=load_registry(), providers={"ad": fake}, order=["ad"])
        ref = app.call("snapshot", window_id="w-1")["observed"]["refs"][0]["ref"]
        r = app.call("select", ref=ref, option="OptA")
        self.assertTrue(r["verified"])
        self.assertEqual(r["checks"][0]["kind"], "readback")
        is_calls = [args for verb, args in fake.calls if verb == "is"]
        self.assertEqual(is_calls[-1]["property"], "selected")

    def test_cua_move_window_reads_back_from_ad(self) -> None:
        fake_cua = FakeProvider(name="cua", capabilities={"move_window", "list_windows"})
        fake_cua.script["move_window"] = ProviderResult(ok=True, data={})
        # cua 自己的 list_windows 故意给错坐标，验证读回走的是 ad
        fake_cua.script["list_windows"] = ProviderResult(
            ok=True, data={"windows": [{"id": "w-1", "x": 0, "y": 0, "width": 100, "height": 100}]}
        )
        fake_ad = FakeProvider(name="ad", capabilities={"list_windows"})
        fake_ad.script["list_windows"] = ProviderResult(
            ok=True, data={"value": [{"id": "w-1", "bounds": {"x": 500, "y": 200, "width": 800, "height": 600}}]}
        )
        app = App(registry=load_registry(), providers={"cua": fake_cua, "ad": fake_ad}, order=["cua", "ad"])
        r = app.call("move_window", window_id="w-1", x=500, y=200)
        self.assertTrue(r["verified"])
        self.assertEqual(r["checks"][0]["kind"], "readback")

    def test_drag_snapshot_diff_before_and_after(self) -> None:
        fake = FakeProvider(name="ad", capabilities={"snapshot", "drag"})
        el_before = [ElementRecord(handle="@s1:e1", role="listitem", name="A", bounds={"x": 10, "y": 10})]
        el_after = [ElementRecord(handle="@s1:e1", role="listitem", name="A", bounds={"x": 120, "y": 10})]
        snap_calls = {"n": 0}

        def _call(verb, args):
            if verb == "snapshot":
                snap_calls["n"] += 1
                return ProviderResult(ok=True, elements=el_before if snap_calls["n"] == 1 else el_after)
            return ProviderResult(ok=True, data={})

        app = App(registry=load_registry(), providers={"ad": fake}, order=["ad"])
        with patch.object(fake, "call", side_effect=_call):
            r = app.call("drag", from_xy=[10, 10], to_xy=[120, 10])
        self.assertTrue(r["verified"])
        self.assertEqual(r["checks"][0]["kind"], "snapshot_diff")
        self.assertTrue(r["checks"][0]["actual"]["changed"])

    def test_elevated_client_and_broker_accept_expected_exit_code(self) -> None:
        from dv.broker_client import InheritedBrokerClient
        from dv.elevation import ElevatedClient

        bc = InheritedBrokerClient.__new__(InheritedBrokerClient)
        with patch.object(bc, "call", return_value={"ok": True}) as m_bc:
            bc.run(caller="c", command="echo hi", expected_exit_code=3)
            self.assertEqual(m_bc.call_args[0][0]["expected_exit_code"], 3)

        ec = ElevatedClient.__new__(ElevatedClient)
        with patch.object(ec, "call", return_value={"ok": True}) as m_ec:
            ec.run(caller="c", command="echo hi", expected_exit_code=3)
            self.assertEqual(m_ec.call_args[0][0]["expected_exit_code"], 3)

    def test_paste_text_retries_ocr_until_rendered(self) -> None:
        fake_ad = FakeProvider(name="ad", capabilities={"clipboard_set", "screenshot"})
        fake_ad.script["clipboard_set"] = ProviderResult(ok=True, data={})
        fake_ad.script["screenshot"] = ProviderResult(ok=True, data={"path": str(ROOT / "README.md")})
        fake_cua = FakeProvider(name="cua", capabilities={"press"})
        fake_cua.script["press"] = ProviderResult(ok=True, data={})
        app = App(registry=load_registry(), providers={"ad": fake_ad, "cua": fake_cua}, order=["ad", "cua"])
        ocr_seq = iter([
            {"text": "", "elapsed_ms": 10},
            {"text": "rendered 2026", "elapsed_ms": 12},
        ])
        with patch("time.sleep"), \
             patch.object(app, "_capture_text", side_effect=lambda *a, **kw: next(ocr_seq)):
            res = app.call("paste_text", text="rendered 2026", window_id="w-1", contains="2026")
        self.assertTrue(res["verified"])
        self.assertEqual(res["checks"][0]["kind"], "assert")
        self.assertTrue(res["checks"][0]["pass"])


class TestShellContractV05(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = ShellService(default_cwd=ROOT)

    def tearDown(self) -> None:
        self.svc.close()

    def test_nonzero_exit_is_ok_true_without_expected_code(self) -> None:
        r = self.svc.run([sys.executable, "-c", "import sys; sys.exit(3)"], caller="t")
        self.assertTrue(r["ok"])
        self.assertFalse(r["verified"])
        self.assertEqual(r["checks"], [])
        self.assertEqual(r["result"]["exit_code"], 3)
        self.assertEqual(r["contract_version"], CONTRACT_VERSION)
        self.assertNotIn("error", r)

    def test_expected_exit_code_sets_exit_code_check(self) -> None:
        r_ok = self.svc.run([sys.executable, "-c", "import sys; sys.exit(3)"], caller="t", expected_exit_code=3)
        self.assertTrue(r_ok["ok"])
        self.assertTrue(r_ok["verified"])
        self.assertEqual(r_ok["checks"][0]["kind"], "exit_code")
        self.assertTrue(r_ok["checks"][0]["pass"])

        r_bad = self.svc.run([sys.executable, "-c", "import sys; sys.exit(3)"], caller="t", expected_exit_code=0)
        self.assertTrue(r_bad["ok"])
        self.assertFalse(r_bad["verified"])
        self.assertFalse(r_bad["checks"][0]["pass"])

    def test_shell_kill_and_timeout_contract(self) -> None:
        job = self.svc.start([sys.executable, "-c", "import time; time.sleep(10)"], caller="t")
        k = self.svc.kill(job.id, caller="t")
        self.assertIsNotNone(k)
        assert k is not None
        self.assertTrue(k["ok"])
        self.assertTrue(k["verified"])
        self.assertEqual(k["checks"][0]["kind"], "presence")
        self.assertEqual(k["contract_version"], CONTRACT_VERSION)

        from dv.shell import _receipt
        killed_r = _receipt(job, "shell_run", 2000, False)
        self.assertFalse(killed_r["ok"])
        self.assertEqual(killed_r["error"]["code"], "cancelled")

        r_tmo = self.svc.run([sys.executable, "-c", "import time; time.sleep(5)"], caller="t", timeout_s=1.0, wait_s=1.0)
        self.assertFalse(r_tmo["ok"])
        self.assertEqual(r_tmo["error"]["code"], "timeout")
        self.assertEqual(r_tmo["retry"], "unsafe")

    def test_shell_status_is_read_verb_with_presence(self) -> None:
        job = self.svc.start([sys.executable, "-c", "print('hi')"], caller="t", wait_for_exit=True)
        st = self.svc.status(job.id, caller="t")
        assert st is not None
        self.assertTrue(st["ok"])
        self.assertTrue(st["verified"])
        self.assertEqual(st["checks"][0]["kind"], "presence")
        self.assertEqual(st["result"]["exit_code"], 0)
        self.assertEqual(st["contract_version"], CONTRACT_VERSION)


if __name__ == "__main__":
    unittest.main()
