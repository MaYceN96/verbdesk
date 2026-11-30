"""App 端到端（用 FakeProvider，不碰真实 UI）。

覆盖：快照注册 anchor、ref 解析成句柄、错误映射、可重试路径、审批拒绝、记录中间件。
"""
from __future__ import annotations

import unittest

import dv.ocr as dv_ocr

from dv.app import App
from dv.errors import VerbError
from dv.middleware import ApproveMiddleware, RecordMiddleware, RetryPolicy, build_default_chain
from dv.provider import ProviderResult
from dv.ref import ElementRecord
from dv.registry import load_registry


def _elements() -> list[ElementRecord]:
    return [
        ElementRecord(handle="@s1:e1", role="button", name="关闭", bounds=(10, 10, 40, 30)),
        ElementRecord(handle="@s1:e2", role="textfield", name="地址栏", bounds=(100, 10, 600, 30)),
        ElementRecord(handle="@s1:e3", role="button", name="", bounds=(700, 10, 20, 20), parent_path=("group",)),
    ]


class TestAppSnapshot(unittest.TestCase):
    def setUp(self) -> None:
        from dv.providers.fake import FakeProvider

        self.reg = load_registry()
        self.fake = FakeProvider(name="ad", capabilities={"snapshot", "find", "click", "set_value", "verify_state"})
        self.fake.with_elements("snapshot", _elements())
        self.fake.script["verify_state"] = ProviderResult(ok=True)
        self.fake.dispatch_ok("click", "set_value")
        self.app = App(registry=self.reg, providers={"ad": self.fake}, order=["ad"])

    def test_snapshot_returns_refs(self) -> None:
        from dv.receipt import CONTRACT_VERSION

        r = self.app.call("snapshot", app="explorer.exe")
        self.assertTrue(r["ok"])
        self.assertFalse(r["verified"])
        self.assertEqual(r["checks"], [])
        self.assertEqual(r["contract_version"], CONTRACT_VERSION)
        self.assertEqual(r["observed"]["ref_count"], 3)
        refs = r["observed"]["refs"]
        self.assertTrue(all(x["ref"].startswith("R") for x in refs))
        self.assertNotIn("@s1:e1", str(refs), "上游句柄不得外泄")

    def test_click_resolves_anchor_to_handle(self) -> None:
        snap = self.app.call("snapshot", app="explorer.exe")
        ref = next(x["ref"] for x in snap["observed"]["refs"] if x["name"] == "关闭")
        r = self.app.call("click", ref=ref)
        self.assertTrue(r["ok"])
        clicked = [args for verb, args in self.fake.calls if verb == "click"][-1]
        self.assertEqual(clicked["_handle"], "@s1:e1")

    def test_click_unknown_ref_is_stale(self) -> None:
        r = self.app.call("click", ref="Rffffff")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "stale_ref")

    def test_versioned_ref_rejects_superseded_snapshot_before_action(self) -> None:
        snap = self.app.call("snapshot", app="explorer.exe")
        ref = next(x for x in snap["observed"]["refs"] if x["name"] == "关闭")
        self.app.call("snapshot", app="explorer.exe")
        before = len([v for v, _ in self.fake.calls if v == "click"])
        result = self.app.call("click", ref=ref["ref"], ref_version=ref["ref_version"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "stale_ref")
        self.assertEqual(len([v for v, _ in self.fake.calls if v == "click"]), before)

    def test_unnamed_button_is_clickable_by_ref(self) -> None:
        snap = self.app.call("snapshot", app="explorer.exe")
        unref = next(x["ref"] for x in snap["observed"]["refs"] if x["name"] == "")
        r = self.app.call("click", ref=unref)
        self.assertTrue(r["ok"], "无名按钮不应该因为没名字就点不到")

    def test_unknown_verb(self) -> None:
        r = self.app.call("no_such_verb")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "unsupported_action")

    def test_unsupported_verb_no_provider(self) -> None:
        r = self.app.call("page_upload", ref="R1")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "unsupported_action")


class TestElementReceipts(unittest.TestCase):
    """元素类动词零命中/全冲突时回执必须可判读。"""

    def _app(self, elements):
        from dv.providers.fake import FakeProvider

        fake = FakeProvider(name="ad", capabilities={"snapshot", "find", "query"})
        fake.script["find"] = ProviderResult(ok=True, elements=elements)
        fake.script["snapshot"] = ProviderResult(ok=True, elements=elements)
        return App(registry=load_registry(), providers={"ad": fake}, order=["ad"])

    def test_find_no_match_reports_zero_with_keys(self) -> None:
        r = self._app([]).call("find", window_id="w-1", name="不存在的元素")
        self.assertTrue(r["ok"])
        self.assertEqual(r["observed"]["refs"], [])
        self.assertEqual(r["observed"]["ref_count"], 0)
        self.assertEqual(r["observed"]["matched"], 0)

    def test_find_all_ambiguous_shows_matched(self) -> None:
        dup = [
            ElementRecord(handle="@s1:e1", role="button", name="删除", parent_path=("group",)),
            ElementRecord(handle="@s1:e2", role="button", name="删除", parent_path=("group",)),
        ]
        r = self._app(dup).call("find", window_id="w-1", name="删除")
        self.assertTrue(r["ok"])
        self.assertEqual(r["observed"]["ref_count"], 0, "同锚冲突不注册")
        self.assertEqual(r["observed"]["matched"], 2, "但命中数是 2，不是「没找到」")

    def test_snapshot_empty_still_has_keys(self) -> None:
        r = self._app([]).call("snapshot", window_id="w-1")
        self.assertEqual(r["observed"]["refs"], [])
        self.assertEqual(r["observed"]["ref_count"], 0)


class TestNoRetryWhenDelivered(unittest.TestCase):
    """动作已送达但写后状态没对上：不许重试（重试=重复输入），且要自查「到底进没进去」。"""

    def _app(self, after):
        """after: 自查时 snapshot 返回的元素（或异常）。"""
        from dv.providers.fake import FakeProvider

        fake = FakeProvider(name="ad", capabilities={"snapshot", "set_value", "get"})
        box = [ElementRecord(handle="@s1:e1", role="textfield", name="消息")]
        state = {"n": 0}

        def snapshot(args):
            state["n"] += 1
            if state["n"] == 1:
                return ProviderResult(ok=True, elements=box)
            if isinstance(after, Exception):
                raise after
            return ProviderResult(ok=True, elements=after)

        fake.script["snapshot"] = snapshot
        fake.script["set_value"] = ProviderResult.fail(
            "ACTION_FAILED: Post-action state does not match the requested change", retryable=True
        )
        app = App(registry=load_registry(), providers={"ad": fake}, order=["ad"])
        self.ref = app.call("snapshot", window_id="w-1")["observed"]["refs"][0]["ref"]
        return app, fake

    def test_delivered_when_text_appears_and_no_retry(self) -> None:
        app, fake = self._app([ElementRecord(handle="@s1:e2", role="document", name="", value="写进去的 x")])
        r = app.call("set_value", ref=self.ref, value="写进去的 x")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "verify_failed")
        self.assertIs(r["error"]["details"]["delivered"], True)
        self.assertEqual(r["error"]["details"]["retry"], "unsafe")
        self.assertEqual(sum(1 for verb, _ in fake.calls if verb == "set_value"), 1)  # 没重试

    def test_not_delivered_when_text_absent(self) -> None:
        app, _ = self._app([ElementRecord(handle="@s1:e2", role="document", name="空", value="")])
        r = app.call("set_value", ref=self.ref, value="写进去的 x")
        self.assertEqual(r["error"]["code"], "verify_failed")
        self.assertIs(r["error"]["details"]["delivered"], False)
        self.assertEqual(r["error"]["details"]["retry"], "safe")

    def test_unknown_when_cannot_read_back(self) -> None:
        from dv.errors import VerbError

        app, _ = self._app(VerbError("provider_unavailable", "读不了"))
        r = app.call("set_value", ref=self.ref, value="写进去的 x")
        self.assertEqual(r["error"]["code"], "verify_failed")
        self.assertIsNone(r["error"]["details"]["delivered"])
        self.assertEqual(r["error"]["details"]["retry"], "unsafe", "读不到就按已送达处理，别冒险重试")

    def test_ref_survives_failed_write(self) -> None:
        app, fake = self._app([ElementRecord(handle="@s1:e2", role="document", name="x", value="x")])
        app.call("set_value", ref=self.ref, value="x")
        fake.script["get"] = ProviderResult(ok=True, data={"value": "x"})
        r = app.call("get", ref=self.ref, property="value")
        self.assertTrue(r["ok"], r.get("error"))


class TestPasteText(unittest.TestCase):
    """`paste_text`：剪贴板 + 物理 ctrl+v（SendInput 打中文会掉字，粘贴不会）。"""

    def _app(self, *, clip_ok: bool = True, press_ok: bool = True):
        from dv.providers.fake import FakeProvider

        ad = FakeProvider(name="ad", capabilities={"clipboard_set"})
        ad.script["clipboard_set"] = (
            ProviderResult(ok=True, data={"chars": 5}) if clip_ok
            else ProviderResult.fail("ACTION_NOT_SUPPORTED: 剪贴板写不了")
        )
        cua = FakeProvider(name="cua", capabilities={"press"})
        cua.script["press"] = (
            ProviderResult(ok=True, data={"effect": "unverifiable"}) if press_ok
            else ProviderResult.fail("background_unavailable: 送不进去")
        )
        return App(registry=load_registry(), providers={"ad": ad, "cua": cua}, order=["ad", "cua"]), ad, cua

    def test_requires_text_and_scope(self) -> None:
        app, _, _ = self._app()
        self.assertEqual(app.call("paste_text", window_id="w-1")["error"]["code"], "invalid_args")
        self.assertEqual(app.call("paste_text", text="x")["error"]["code"], "invalid_args")

    def test_clipboard_failure_is_reported(self) -> None:
        app, _, _ = self._app(clip_ok=False)
        r = app.call("paste_text", text="中文", window_id="w-1")
        self.assertEqual(r["error"]["code"], "provider_unavailable")

    def test_paste_failure_is_needs_foreground(self) -> None:
        app, _, _ = self._app(press_ok=False)
        r = app.call("paste_text", text="中文", window_id="w-1")
        self.assertEqual(r["error"]["code"], "needs_foreground")

    def test_unverifiable_by_default(self) -> None:
        app, ad, cua = self._app()
        r = app.call("paste_text", text="中文", window_id="w-1")
        self.assertTrue(r["ok"], r.get("error"))
        self.assertFalse(r["verified"])
        self.assertEqual(r["extras"]["verify"], "unverifiable")
        self.assertEqual(r["observed"]["data"]["clipboard_chars"], 2)
        self.assertTrue(r["observed"]["data"]["paste"]["ok"])
        self.assertEqual(cua.calls[0][1]["combo"], "ctrl+v")
        self.assertTrue(cua.calls[0][1]["foreground"])
        self.assertEqual(ad.calls[0][0], "clipboard_set")

    def test_contains_uses_ocr(self) -> None:
        app, _, _ = self._app()
        original = App._capture_text
        App._capture_text = lambda self, scope, **kw: {"text": "dv 适配层：中文 2026", "elapsed_ms": 5}
        try:
            r = app.call("paste_text", text="中文 2026", window_id="w-1", contains="2026")
        finally:
            App._capture_text = original
        self.assertTrue(r["verified"])
        self.assertEqual(r["extras"]["verify"], "ocr")


class TestReadText(unittest.TestCase):
    """`read_text`：本地截图 + OCR（给没有无障碍树的目标用）。"""

    def _app(self, with_shot: bool = True):
        from dv.providers.fake import FakeProvider

        caps = {"screenshot"} if with_shot else set()
        fake = FakeProvider(name="ad", capabilities=caps)
        fake.script["screenshot"] = ProviderResult(ok=True, data={"path": "/tmp/never.png"})
        return App(registry=load_registry(), providers={"ad": fake}, order=["ad"])

    def _app_with_windows(self, windows: list[dict]):
        """带 list_windows 的假 provider：验 app 名 → window_id 的解析。"""
        from dv.providers.fake import FakeProvider

        fake = FakeProvider(name="ad", capabilities={"screenshot", "list_windows"})
        fake.script["screenshot"] = ProviderResult(ok=True, data={"path": "/tmp/never.png"})
        fake.script["list_windows"] = ProviderResult(ok=True, data={"value": windows})
        return App(registry=load_registry(), providers={"ad": fake}, order=["ad"]), fake

    def test_app_name_is_resolved_to_window_id(self) -> None:
        app, fake = self._app_with_windows([{"id": "w-42", "app_name": "msedge.exe", "title": "Edge"}])
        original = dv_ocr.ocr_image
        dv_ocr.ocr_image = lambda path, **kw: {"text": "hello", "lang": "eng", "psm": 6,
                                               "region": None, "elapsed_ms": 5, "engine": "tesseract"}
        try:
            r = app.call("read_text", app="msedge.exe")
        finally:
            dv_ocr.ocr_image = original
        self.assertTrue(r["ok"], r.get("error"))
        shot = [a for v, a in fake.calls if v == "screenshot"][-1]
        self.assertEqual(shot.get("window_id"), "w-42", f"app 名不该被当 window_id 传下去：{shot}")
        self.assertNotIn("app", {k for k in shot if shot[k] == "msedge.exe"})

    def test_ambiguous_app_is_rejected_not_guessed(self) -> None:
        app, _ = self._app_with_windows([
            {"id": "w-1", "app_name": "msedge.exe", "title": "A"},
            {"id": "w-2", "app_name": "msedge.exe", "title": "B"},
        ])
        r = app.call("read_text", app="msedge.exe")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "invalid_args")
        self.assertIn("window_id", r["error"]["message"])

    def test_requires_scope(self) -> None:
        r = self._app().call("read_text")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "invalid_args")

    def test_missing_engine_is_not_faked(self) -> None:
        from dv.ocr import OcrUnavailable

        app = self._app()
        original = dv_ocr.find_tesseract
        dv_ocr.find_tesseract = lambda: (_ for _ in ()).throw(OcrUnavailable("没有 Tesseract"))
        try:
            r = app.call("read_text", window_id="w-1")
        finally:
            dv_ocr.find_tesseract = original
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "provider_unavailable")
        self.assertIn("Tesseract", r["error"]["message"])

    def test_returns_text_and_contains(self) -> None:
        app = self._app()
        original = dv_ocr.ocr_image
        dv_ocr.ocr_image = lambda path, **kw: {"text": "dv adapter: wechat send test", "lang": "eng",
                                               "psm": 6, "region": None, "elapsed_ms": 12, "engine": "tesseract"}
        try:
            r = app.call("read_text", window_id="w-1", contains="WECHAT SEND")
        finally:
            dv_ocr.ocr_image = original
        data = r["observed"]["data"]
        self.assertTrue(r["ok"])
        self.assertTrue(data["found"], "contains 应该不区分大小写")
        self.assertIn("wechat send test", data["text"])

    def test_no_screenshot_capability(self) -> None:
        r = self._app(with_shot=False).call("read_text", window_id="w-1")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "provider_unavailable")


class TestPageVerify(unittest.TestCase):
    """page_* 的 verified 只用上游真有的证据。"""

    def _app(self, data: dict, capabilities=("page_navigate", "page_click_at")):
        from dv.providers.fake import FakeProvider

        fake = FakeProvider(name="cua", capabilities=set(capabilities))
        for v in capabilities:
            fake.script[v] = ProviderResult(ok=True, data=dict(data))
        return App(registry=load_registry(), providers={"cua": fake}, order=["cua"])

    def test_navigate_verified_by_upstream_url(self) -> None:
        app = self._app({"url": "http://127.0.0.1:8765/pages/index.html", "status": "ok"})
        r = app.call("page_navigate", target_id="bt-1", tab_id="tab-1",
                     url="http://127.0.0.1:8765/pages/index.html")
        self.assertTrue(r["ok"], r.get("error"))
        self.assertTrue(r["verified"], "上游回执 url 对上了就该 verified:true")
        self.assertEqual(r["extras"]["verify"], "upstream_url")

    def test_navigate_url_mismatch_is_not_verified(self) -> None:
        app = self._app({"url": "http://127.0.0.1:8765/other.html", "status": "ok"})
        r = app.call("page_navigate", target_id="bt-1", tab_id="tab-1",
                     url="http://127.0.0.1:8765/pages/index.html")
        self.assertFalse(r["verified"])

    def test_click_unverifiable_says_so(self) -> None:
        app = self._app({"effect": "unverifiable", "delivery": {"mode": "background"}})
        r = app.call("page_click_at", target_id="bt-1", tab_id="tab-1", x=1, y=2)
        self.assertTrue(r["ok"])
        self.assertFalse(r["verified"])
        self.assertEqual(r["extras"]["verify"], "unverifiable", "出处不该写成 verify_state")

    def test_trailing_slash_is_not_a_difference(self) -> None:
        app = self._app({"url": "http://x/y/"})
        r = app.call("page_navigate", target_id="bt-1", tab_id="tab-1", url="http://x/y")
        self.assertTrue(r["verified"])


class TestScreenshotLandsOnDisk(unittest.TestCase):
    """`screenshot` 一律落盘：回执只带路径，不塞 base64。"""

    def _app(self, data: dict):
        from pathlib import Path as _P
        from dv.providers.fake import FakeProvider

        fake = FakeProvider(name="ad", capabilities={"screenshot"})
        fake.script["screenshot"] = ProviderResult(ok=True, data=dict(data))
        return App(registry=load_registry(), providers={"ad": fake}, order=["ad"]), fake

    def test_base64_is_written_to_disk(self) -> None:
        import base64
        import tempfile

        png = bytes([0x89]) + b"PNG" + bytes([0x0d, 0x0a, 0x1a, 0x0a]) + b"0" * 400
        app, _ = self._app({"data": base64.b64encode(png).decode(), "format": "png",
                            "width": 10, "height": 10})
        with tempfile.TemporaryDirectory() as tmp:
            from pathlib import Path
            target = Path(tmp) / "shot.png"
            r = app.call("screenshot", window_id="w-1", path=str(target))
            data = r["observed"]["data"]
            self.assertTrue(r["ok"], r.get("error"))
            self.assertEqual(data["path"], str(target))
            self.assertTrue(target.exists(), "文件没落盘")
            self.assertEqual(target.read_bytes(), png)
            self.assertNotIn("data", data, "回执里不该再留 base64")
            self.assertEqual(data.get("bytes"), len(png))

    def test_inline_keeps_base64_when_asked(self) -> None:
        import base64

        png = base64.b64encode(bytes([0x89]) + b"PNG" + b"1" * 300).decode()
        app, fake = self._app({"data": png, "format": "png"})
        r = app.call("screenshot", window_id="w-1", inline=True)
        self.assertTrue(r["ok"], r.get("error"))
        self.assertEqual((r["observed"]["data"] or {}).get("data"), png)


class TestDeadParams(unittest.TestCase):
    """文档写过而实现不接受的参数：当场 invalid_args，不再落成 stale_ref。"""

    def _app(self):
        from dv.providers.fake import FakeProvider

        fake = FakeProvider(name="cua", capabilities={"page_state"})
        return App(registry=load_registry(), providers={"cua": fake}, order=["cua"])

    def test_binding_is_rejected_with_the_right_chain(self) -> None:
        r = self._app().call("page_state", binding="w-1")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "invalid_args")
        msg = r["error"]["message"]
        self.assertIn("binding", msg)
        self.assertIn("target_id", msg)      # 报错必须告诉人正确写法
        self.assertIn("tab_id", msg)

    def test_focus_is_rejected(self) -> None:
        r = self._app().call("page_type", focus=True, text="x")
        self.assertEqual(r["error"]["code"], "invalid_args")
        self.assertIn("paste_text", r["error"]["message"])

    def test_verb_that_declares_the_name_still_works(self) -> None:
        """"select" 自己声明了 option，不能被这层拦掉。"""
        from dv.providers.fake import FakeProvider

        fake = FakeProvider(name="cua", capabilities={"select"})
        app = App(registry=load_registry(), providers={"cua": fake}, order=["cua"])
        r = app.call("select", ref="R1", option="b")
        self.assertNotEqual((r.get("error") or {}).get("code"), "invalid_args")


class TestLaunchWindow(unittest.TestCase):
    """launch_app 回执必须带**真实承载窗口**（UWP 的 pid 是跳板进程）。"""

    def _app(self, windows_after):
        from dv.providers.fake import FakeProvider

        fake = FakeProvider(name="ad", capabilities={"launch_app", "list_windows"})
        fake.script["launch_app"] = ProviderResult(ok=True, data={"pid": 7980, "app": "notepad.exe"})
        state = {"n": 0}

        def list_windows(args):
            state["n"] += 1
            return ProviderResult(ok=True, data=[] if state["n"] == 1 else windows_after)

        fake.script["list_windows"] = list_windows
        return App(registry=load_registry(), providers={"ad": fake}, order=["ad"])

    def test_receipt_carries_real_window_and_launcher_pid(self) -> None:
        app = self._app([{"id": "w-1312056", "pid": 14004, "title": "无标题 - Notepad", "app_name": "Notepad.exe"}])
        r = app.call("launch_app", app="notepad.exe")
        data = r["observed"]["data"]
        self.assertEqual(data["window"]["id"], "w-1312056")
        self.assertEqual(data["window"]["pid"], 14004)
        self.assertEqual(data["pid"], 14004, "pid 要给真实窗口的")
        self.assertEqual(data["launcher_pid"], 7980, "跳板 pid 降级保留")
        self.assertTrue(data["pid_is_launcher"])

    def test_no_window_is_reported_not_hidden(self) -> None:
        from dv.errors import VerbError

        from dv.providers.fake import FakeProvider

        fake = FakeProvider(name="ad", capabilities={"launch_app", "list_windows"})
        fake.script["launch_app"] = ProviderResult(ok=True, data={"pid": 7980})
        fake.script["list_windows"] = lambda args: (_ for _ in ()).throw(VerbError("provider_unavailable", "x"))
        app = App(registry=load_registry(), providers={"ad": fake}, order=["ad"])
        data = app.call("launch_app", app="notepad.exe")["observed"]["data"]
        self.assertIsNone(data["window"])
        self.assertTrue(data["window_absent"])


class TestUpstreamVerification(unittest.TestCase):
    """没有 verify_state 的 provider（ad）要拿上游回执自带的证据判 verified。"""

    def _app(self, data):
        from dv.providers.fake import FakeProvider

        fake = FakeProvider(name="ad", capabilities={"snapshot", "set_value", "click"})
        fake.script["snapshot"] = ProviderResult(
            ok=True, elements=[ElementRecord(handle="@s1:e1", role="textfield", name="输入")]
        )
        fake.script["set_value"] = ProviderResult(ok=True, data=data)
        fake.script["click"] = ProviderResult(ok=True, data=data)
        app = App(registry=load_registry(), providers={"ad": fake}, order=["ad"])
        self.ref = app.call("snapshot", window_id="w-1")["observed"]["refs"][0]["ref"]
        return app

    def test_post_state_matches_is_verified(self) -> None:
        app = self._app({"post_state": {"value": "ZZZ"}, "disposition": {"delivery": "delivered_verified"}})
        r = app.call("set_value", ref=self.ref, value="ZZZ")
        self.assertTrue(r["verified"], r.get("error"))
        self.assertEqual(r["extras"]["verify"], "upstream")

    def test_post_state_mismatch_is_not_verified(self) -> None:
        r = self._app({"post_state": {"value": "别的值"}}).call("set_value", ref=self.ref, value="ZZZ")
        self.assertFalse(r["verified"])

    def test_all_steps_verified_is_verified(self) -> None:
        app = self._app({"steps": [{"label": "a", "verified": True}, {"label": "b", "verified": True}]})
        r = app.call("set_value", ref=self.ref, value="ZZZ")
        self.assertTrue(r["verified"])
        self.assertEqual(r["checks"][0]["kind"], "readback")

    def test_click_always_unverified(self) -> None:
        app = self._app({"steps": [{"label": "a", "verified": True}]})
        r = app.call("click", ref=self.ref)
        self.assertFalse(r["verified"])
        self.assertEqual(r["checks"], [])

    def test_any_step_unverified_is_not_verified(self) -> None:
        app = self._app({"steps": [{"label": "a", "verified": True}, {"label": "b", "verified": False}]})
        self.assertFalse(app.call("set_value", ref=self.ref, value="ZZZ")["verified"])

    def test_delivered_unverified_is_not_verified(self) -> None:
        app = self._app({"disposition": {"delivery": "delivered_unverified"}})
        self.assertFalse(app.call("click", ref=self.ref)["verified"])

    def test_no_evidence_says_not_attempted(self) -> None:
        r = self._app({"action": "click"}).call("click", ref=self.ref)
        self.assertFalse(r["verified"])
        self.assertEqual(r["extras"]["verify"], "not_attempted")


class TestAppRetry(unittest.TestCase):
    def setUp(self) -> None:
        from dv.providers.fake import FakeProvider

        self.reg = load_registry()
        self.fake = FakeProvider(name="ad", capabilities={"snapshot", "click"})
        self.fake.with_elements("snapshot", _elements())
        self.app = App(registry=self.reg, providers={"ad": self.fake}, order=["ad"])

    def test_stale_ref_retries_once_after_refresh(self) -> None:
        snap = self.app.call("snapshot", app="explorer.exe")
        ref = next(x["ref"] for x in snap["observed"]["refs"] if x["name"] == "关闭")

        state = {"n": 0}

        def script(args):
            state["n"] += 1
            if state["n"] == 1:
                return ProviderResult.fail("No live element matches the saved ref's recorded identity")
            return ProviderResult(ok=True)

        self.fake.script["click"] = script
        r = self.app.call("click", ref=ref, app="explorer.exe")
        self.assertTrue(r["ok"])
        self.assertEqual(r["extras"]["attempts"], 2)
        self.assertEqual(state["n"], 2)
        # 重试前应刷新过快照
        self.assertGreaterEqual(sum(1 for v, _ in self.fake.calls if v == "snapshot"), 2)

    def test_ambiguous_does_not_retry(self) -> None:
        from dv.providers.fake import FakeProvider

        twin1 = ElementRecord(handle="a", role="button", name="", bounds=(0, 0, 5, 5), parent_path=("g",))
        twin2 = ElementRecord(handle="b", role="button", name="", bounds=(9, 0, 5, 5), parent_path=("g",))
        fake = FakeProvider(name="ad", capabilities={"snapshot", "click"})
        fake.with_elements("snapshot", [twin1, twin2])
        app = App(registry=self.reg, providers={"ad": fake}, order=["ad"])
        app.call("snapshot", app="x")
        before = len(fake.calls)
        r = app.call("click", ref=twin1.anchor)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "ambiguous_ref")
        self.assertEqual(len(fake.calls), before, "ambiguous 不应触发任何 provider 调用")


class TestMiddleware(unittest.TestCase):
    def setUp(self) -> None:
        from dv.providers.fake import FakeProvider

        self.reg = load_registry()
        self.fake = FakeProvider(name="ad", capabilities={"snapshot", "click"})
        self.fake.with_elements("snapshot", _elements())
        self.fake.script["click"] = ProviderResult(ok=True)

    def test_deny_middleware(self) -> None:
        chain, recorder = build_default_chain(approver=lambda verb, args: False)
        app = App(registry=self.reg, providers={"ad": self.fake}, order=["ad"], middleware=chain)
        snap = app.call("snapshot", app="x")
        ref = snap["observed"]["refs"][0]["ref"]
        r = app.call("click", ref=ref)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "denied")

    def test_record_middleware_masks_secrets(self) -> None:
        chain, recorder = build_default_chain()
        app = App(registry=self.reg, providers={"ad": self.fake}, order=["ad"], middleware=chain)
        app.call("snapshot", app="x")
        app.call("set_value", ref="R0", value="hunter2", password="hunter2")
        entry = recorder.entries[-1]
        self.assertEqual(entry["verb"], "set_value")
        self.assertEqual(entry["args"]["password"], "***")
        self.assertEqual(entry["args"]["value"], "hunter2", "普通值不该被脱敏")


class TestHealth(unittest.TestCase):
    def test_health_sweep_marks_unhealthy(self) -> None:
        from dv.providers.fake import FakeProvider

        ok = FakeProvider(name="ad", capabilities={"snapshot"})
        bad = FakeProvider(name="cua", capabilities={"snapshot"})
        bad.healthy = False
        app = App(registry=load_registry(), providers={"ad": ok, "cua": bad}, order=["ad", "cua"])
        report = app.health()
        self.assertTrue(report["ad"]["ok"])
        self.assertFalse(report["cua"]["ok"])
        self.assertEqual(report["cua"]["error"]["code"], "provider_unavailable")


if __name__ == "__main__":
    unittest.main()
