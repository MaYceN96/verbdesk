"""核心契约测试：动词表 / ref / 错误映射 / 回执 / 路由。

跑法：python -m unittest discover -s tests -t .
"""
from __future__ import annotations

import json
import time
import unittest
from pathlib import Path

from dv.errors import ERROR_CODES, VerbError, map_upstream
from dv.provider import ProviderResult
from dv.receipt import Receipt
from dv.ref import AnchorStore, ElementRecord, anchor_id, normalize_name
from dv.registry import load_registry
from dv.router import Router

ROOT = Path(__file__).resolve().parent.parent


class TestRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self.reg = load_registry()

    def test_verb_count_and_groups(self) -> None:
        self.assertEqual(len(self.reg), 73)
        groups = self.reg.groups()
        self.assertEqual(groups["page"], 10)
        self.assertEqual(groups["window"], 12)
        self.assertEqual(groups["read"], 7)
        self.assertEqual(sum(groups.values()), 73)

    def test_every_verb_has_unique_id_and_map(self) -> None:
        ids = [v.id for v in self.reg.all()]
        self.assertEqual(len(ids), len(set(ids)))
        for v in self.reg.all():
            if "own" in v.map:      # 本地动词（read_text）不经 provider 路由
                continue
            self.assertIn("ad", v.map)
            self.assertIn("cua", v.map)

    def test_coverage_matches_verbs_doc(self) -> None:
        """VERBS.md 的覆盖总览必须与 Registry.coverage() 一致。"""
        cov = self.reg.coverage()
        doc = (ROOT / "VERBS.md").read_text(encoding="utf-8")
        for provider, st in cov.items():
            self.assertIn(str(st["full"]), doc)
            self.assertIn(str(st["partial"]), doc)
            self.assertIn(str(st["none"]), doc)

    def test_unknown_verb(self) -> None:
        with self.assertRaises(KeyError):
            self.reg.get("no_such_verb")
        self.assertNotIn("no_such_verb", self.reg)


class TestRef(unittest.TestCase):
    def test_normalize_strips_progress(self) -> None:
        self.assertEqual(normalize_name("心事说给影子听 00:16/59:59"), "心事说给影子听")
        self.assertEqual(normalize_name("下载中 45%"), "下载中")
        self.assertEqual(normalize_name("更新于 3分钟前"), "更新于")
        self.assertEqual(normalize_name("  提交  "), "提交")

    def test_anchor_stable_across_progress(self) -> None:
        a = ElementRecord(handle="h1", role="video", name="视频 00:16/59:59", parent_path=("document",))
        b = ElementRecord(handle="h2", role="video", name="视频 01:36/59:59", parent_path=("document",))
        self.assertEqual(a.anchor, b.anchor, "进度变化不应改变 anchor")

    def test_anchor_differs_by_role_or_path(self) -> None:
        a = ElementRecord(handle="h", role="button", name="提交")
        b = ElementRecord(handle="h", role="link", name="提交")
        c = ElementRecord(handle="h", role="button", name="提交", parent_path=("menu",))
        self.assertNotEqual(a.anchor, b.anchor)
        self.assertNotEqual(a.anchor, c.anchor)
        self.assertEqual(anchor_id("button", "提交", ()), a.anchor)

    def test_register_and_resolve(self) -> None:
        store = AnchorStore()
        el = ElementRecord(handle="@s1:e1", role="button", name="关闭")
        refs = store.register_snapshot("ad", [el])
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0].ref, el.anchor)
        self.assertEqual(store.resolve("ad", refs[0].ref).handle, "@s1:e1")
        # 人类可读形态也能用
        self.assertEqual(store.resolve("ad", refs[0].label).handle, "@s1:e1")

    def test_ambiguous_is_refused(self) -> None:
        store = AnchorStore()
        twin1 = ElementRecord(handle="a", role="button", name="", bounds=(0, 0, 10, 10), parent_path=("group",))
        twin2 = ElementRecord(handle="b", role="button", name="", bounds=(20, 0, 10, 10), parent_path=("group",))
        refs = store.register_snapshot("ad", [twin1, twin2])
        self.assertEqual(refs, [], "冲突项不应对外暴露")
        with self.assertRaises(VerbError) as ctx:
            store.resolve("ad", twin1.anchor)
        self.assertEqual(ctx.exception.code, "ambiguous_ref")
        self.assertEqual(len(ctx.exception.extras["candidates"]), 2)

    def test_unknown_ref_is_stale(self) -> None:
        store = AnchorStore()
        with self.assertRaises(VerbError) as ctx:
            store.resolve("ad", "R000000")
        self.assertEqual(ctx.exception.code, "stale_ref")

    def test_stale_ref_explains_its_scope(self) -> None:
        """stale_ref 必须说清 ref 的作用域（跨连接的旧 ref 不是 bug）。"""
        store = AnchorStore()
        with self.assertRaises(VerbError) as ctx:
            store.resolve("ad", "R000000")
        msg = str(ctx.exception)
        self.assertIn("MCP 会话", msg)
        self.assertIn("snapshot", msg)

    def test_stale_ref_after_ttl_explains_scope(self) -> None:
        store = AnchorStore(ttl_s=0.005)   # ttl_s=0 是「关掉 TTL」，不是「立刻过期」
        refs = store.register_snapshot("ad", [ElementRecord(handle="h", role="textfield", name="正文")])
        time.sleep(0.02)
        with self.assertRaises(VerbError) as ctx:
            store.resolve("ad", refs[0].ref)
        self.assertEqual(ctx.exception.code, "stale_ref")
        self.assertIn("MCP 会话", str(ctx.exception))

    def test_session_scope_is_isolated(self) -> None:
        """会话内快照不许覆盖默认命名空间的句柄（H04 踩过：会话结束后 'Snapshot not found'）。"""
        store = AnchorStore()
        el = ElementRecord(handle="default-handle", role="textfield", name="正文")
        refs = store.register_snapshot("ad", [el])
        store.register_snapshot("ad", [ElementRecord(handle="session-handle", role="textfield", name="正文")], scope="run-1")
        self.assertEqual(store.resolve("ad", refs[0].ref).handle, "default-handle")
        self.assertEqual(store.resolve("ad", refs[0].ref, "run-1").handle, "session-handle")

    def test_resolve_after_re_snapshot_updates_handle(self) -> None:
        store = AnchorStore()
        el = ElementRecord(handle="old", role="button", name="提交")
        refs = store.register_snapshot("ad", [el])
        store.register_snapshot("ad", [ElementRecord(handle="new", role="button", name="提交")])
        self.assertEqual(store.resolve("ad", refs[0].ref).handle, "new")

    def test_versioned_ref_detects_snapshot_drift(self) -> None:
        store = AnchorStore()
        ref = store.register_snapshot("ad", [ElementRecord(handle="old", role="button", name="提交")])[0]
        store.register_snapshot("ad", [ElementRecord(handle="new", role="button", name="提交")])
        with self.assertRaises(VerbError) as ctx:
            store.resolve_versioned("ad", ref.ref, ref_version=ref.version)
        self.assertEqual(ctx.exception.code, "stale_ref")

    def test_invalidate_clears_ambiguous_anchor(self) -> None:
        store = AnchorStore()
        a = ElementRecord(handle="a", role="button", name="保存", parent_path=("group",))
        b = ElementRecord(handle="b", role="button", name="保存", parent_path=("group",))
        store.register_snapshot("ad", [a, b])
        store.invalidate("ad", a.anchor)
        store.register_snapshot("ad", [ElementRecord(handle="fresh", role="button", name="保存", parent_path=("group",))], merge=True)
        self.assertEqual(store.resolve("ad", a.anchor).handle, "fresh")


class TestErrors(unittest.TestCase):
    def test_codes_are_closed_set(self) -> None:
        from dv.errors import RETRYABLE

        self.assertEqual(len(ERROR_CODES), 14)
        for c in ("busy", "limit_exceeded", "cancelled", "internal_error"):
            self.assertIn(c, ERROR_CODES)
            self.assertNotIn(c, RETRYABLE)
        with self.assertRaises(ValueError):
            VerbError("something_new")

    def test_detail_and_details_dual_emit(self) -> None:
        err = VerbError("busy", "locked", retry_after=3, reason="session_busy").to_dict()
        self.assertEqual(err["detail"], {"retry_after": 3, "reason": "session_busy"})
        self.assertEqual(err["details"], err["detail"])

    def test_upstream_mapping_table(self) -> None:
        cases = {
            "No live element matches the saved ref's recorded identity": "stale_ref",
            "Saved ref was not proven unique when it was captured": "ambiguous_ref",
            "AMBIGUOUS_TARGET: ref 没法证明唯一": "ambiguous_ref",
            "POLICY_DENIED: headless": "denied",
            "browser_consent_required": "denied",
            "background_unavailable": "needs_foreground",
            "requires --headed": "needs_foreground",
            "needs_foreground: press 不带 app/window_id 时是全局按键": "needs_foreground",
            # 上游 close-app 实测原文（5.06s）
            "TIMEOUT: Operation exceeded its deadline — The target application may be busy or unresponsive": "timeout",
            "ad 超时（60s）：close-app notepad.exe…": "timeout",
            # wait 的「没等到」不能被通用 timeout 抢走
            "Element did not match within 30000ms": "not_visible",
            "invalid_args: press 需要 combo": "invalid_args",
            "ACTION_NOT_SUPPORTED: SetFocus is not available": "unsupported_action",
            "element is offscreen": "not_visible",
            "pid 123 has no on-screen window": "not_visible",
            "daemon transport error on pipe": "provider_unavailable",
        }
        for raw, expected in cases.items():
            code, _retry = map_upstream(raw)
            self.assertEqual(code, expected, f"{raw!r} → {code}")

    def test_action_failed_retryable(self) -> None:
        self.assertEqual(map_upstream("ACTION_FAILED: tree walk", retryable=True), ("stale_ref", True))
        self.assertEqual(map_upstream("ACTION_FAILED: tree walk", retryable=False), ("not_visible", False))

    def test_unknown_error_not_disguised(self) -> None:
        code, retry = map_upstream("something unheard of")
        self.assertEqual(code, "unsupported_action")
        self.assertFalse(retry)


class TestAdNotificationBuilders(unittest.TestCase):
    def test_dismiss_all_preserves_app_scope(self) -> None:
        from dv.providers.ad import AgentDesktopProvider, _b_dismiss_all
        provider = AgentDesktopProvider(exe="agent-desktop.exe")
        self.assertEqual(_b_dismiss_all(provider, {"app": "DV fixture"}),
                         ["dismiss-all-notifications", "--app", "DV fixture"])

    def test_all_codes_documented(self) -> None:
        doc = (ROOT / "ERRORS.md").read_text(encoding="utf-8")
        for code in ERROR_CODES:
            self.assertIn(f"`{code}`", doc, f"{code} 未写进 ERRORS.md")


class TestReceipt(unittest.TestCase):
    def test_required_fields(self) -> None:
        from dv.receipt import CONTRACT_VERSION, error_receipt

        r = Receipt(verb="click", provider="ad", ref="R1", verified=True)
        d = r.to_dict()
        for key in ("ok", "verb", "provider", "verified", "checks", "observed", "result", "contract_version", "duration_ms"):
            self.assertIn(key, d)
        self.assertEqual(d["ref"], "R1")
        self.assertEqual(d["contract_version"], CONTRACT_VERSION)
        self.assertFalse(d["verified"], "checks 为空时 verified 必为 False")

        er = error_receipt("click", "ad", {"code": "timeout", "message": "tmo"})
        self.assertEqual(er["contract_version"], CONTRACT_VERSION)
        self.assertFalse(er["ok"])
        self.assertFalse(er["verified"])
        self.assertEqual(er["checks"], [])


class _Reg:
    pass


class TestCuaTranslate(unittest.TestCase):
    """cua 的三条硬约束：session 必须带、window_id 要整数、pid 要有。"""

    def setUp(self) -> None:
        from dv.providers.cua import CuaDriverProvider

        self.prov = CuaDriverProvider(exe="cua-driver.exe", socket=None, session="dv-test")

    def test_window_id_is_int_and_session_present(self) -> None:
        out = self.prov._translate("snapshot", "get_window_state", None, {"window_id": "w-657364"})
        self.assertEqual(out["window_id"], 657364)
        # session 标签带进程号（同名会话 end 过就 start 不回来，见 PROVIDERS 实测账）
        self.assertTrue(out["session"].startswith("dv-test"))
        self.assertIs(out["include_screenshot"], False)
        self.assertEqual(out["tree_format"], "elements")

    def test_snapshot_forwards_upstream_tree_limits(self) -> None:
        out = self.prov._translate(
            "snapshot", "get_window_state", None,
            {"window_id": "w-1", "max_elements": 800, "max_depth": 20},
        )
        self.assertEqual(out["max_elements"], 800)
        self.assertEqual(out["max_depth"], 20)

    def test_query_is_projected_by_upstream(self) -> None:
        out = self.prov._translate(
            "query", "get_window_state", None,
            {"window_id": "w-1", "query": "评论"},
        )
        self.assertEqual(out["query"], "评论")

    def test_scroll_forwards_direction_and_amount(self) -> None:
        out = self.prov._translate(
            "scroll", "scroll", None,
            {"window_id": "w-1", "direction": "down", "amount": 400},
        )
        self.assertEqual(out["direction"], "down")
        self.assertEqual(out["amount"], 400)

    def test_verify_state_forwards_predicates_and_sampling_options(self) -> None:
        options = {"expect": [{"window": {"exists": True}}], "timeout_ms": 0,
                   "stable_samples": 1, "include_screenshot": False}
        out = self.prov._translate(
            "verify_state", "verify_state", None,
            {"window_id": "w-1", "pid": 42, "session": "fixture", **options},
        )
        self.assertEqual(out, {"window_id": 1, "pid": 42, "session": "fixture", **options})

    def test_drag_forwards_coordinate_payload(self) -> None:
        out = self.prov._translate(
            "drag", "drag", None,
            {"window_id": "w-1", "from_x": 1, "from_y": 2, "to_x": 3, "to_y": 4, "duration": 300},
        )
        self.assertEqual((out["from_x"], out["from_y"], out["to_x"], out["to_y"]), (1.0, 2.0, 3.0, 4.0))
        self.assertEqual(out["duration_ms"], 300)

    def test_element_results_preserve_tree_completeness_metadata(self) -> None:
        env = {
            "ok": True,
            "elements": [{"element_token": "s1:0", "role": "Button", "label": "评论"}],
            "total_element_count": 1200,
            "returned_element_count": 4,
            "elements_complete": True,
        }
        self.prov._ensure_session = lambda: None
        self.prov.run_json = lambda argv, timeout_s=None: env
        result = self.prov.call("query", {"window_id": "w-1", "query": "评论"})
        self.assertTrue(result.ok)
        self.assertIsNotNone(result.elements)
        self.assertEqual(len(result.elements), 1)
        self.assertEqual(result.data["total_element_count"], 1200)
        self.assertEqual(result.data["returned_element_count"], 4)
        self.assertTrue(result.data["elements_complete"])

    def test_cua_duplicate_same_level_elements_get_actionable_refs(self) -> None:
        from dv.providers.cua import _elements

        elements = _elements({"elements": [
            {"element_token": "s1:0", "role": "Button", "label": "保存", "depth": 2},
            {"element_token": "s1:1", "role": "Button", "label": "保存", "depth": 2},
        ]}, "snapshot", {})
        self.assertEqual(len(elements), 2)
        self.assertNotEqual(elements[0].anchor, elements[1].anchor)
        self.assertEqual(elements[1].parent_path[-1], "sibling:1")

    def test_ref_becomes_element_token(self) -> None:
        out = self.prov._translate("click", "click", None, {"_handles": {"ref": "s1:e8"}, "window_id": "w-1"})
        self.assertEqual(out["element_token"], "s1:e8")
        self.assertNotIn("ref", out)

    def test_press_forwards_exact_target_pid_and_hwnd(self) -> None:
        out = self.prov._translate(
            "press", "press_key", None,
            {"combo": "z", "pid": 1234, "window_id": "w-5678"},
        )
        self.assertEqual(out["key"], "z")
        self.assertEqual(out["pid"], 1234)
        self.assertEqual(out["window_id"], 5678)

    def test_actions_map_to_click_action(self) -> None:
        for verb, action in (("toggle", "toggle"), ("expand", "expand"), ("select", "select")):
            _tool, act = __import__("dv.providers.cua", fromlist=["VERB_PLAN"]).VERB_PLAN[verb]
            self.assertEqual(act, action)

    def test_explicit_session_wins(self) -> None:
        out = self.prov._translate("snapshot", "get_window_state", None, {"window_id": "w-1", "session": "custom"})
        self.assertEqual(out["session"], "custom")


class TestRouter(unittest.TestCase):
    def setUp(self) -> None:
        from dv.providers.fake import FakeProvider

        self.reg = load_registry()
        self.ad = FakeProvider(name="ad", capabilities={"snapshot", "click"})
        self.cua = FakeProvider(name="cua", capabilities={"snapshot", "page_click", "collapse"})
        self.router = Router(self.reg, {"ad": self.ad, "cua": self.cua}, order=["ad", "cua"])

    def test_prefers_order(self) -> None:
        name, _prov = self.router.pick("snapshot")
        self.assertEqual(name, "ad")

    def test_falls_back_when_capability_missing(self) -> None:
        name, _prov = self.router.pick("page_click")
        self.assertEqual(name, "cua")

    def test_unsupported_when_no_capability(self) -> None:
        with self.assertRaises(VerbError) as ctx:
            self.router.pick("page_upload")
        self.assertEqual(ctx.exception.code, "unsupported_action")

    def test_unhealthy_is_pruned(self) -> None:
        self.router.mark_unhealthy("ad")
        name, _prov = self.router.pick("snapshot")
        self.assertEqual(name, "cua")

    def test_force_respects_registry_provider_boundary(self) -> None:
        with self.assertRaises(VerbError) as ctx:
            self.router.force("cua", "collapse")
        self.assertEqual(ctx.exception.code, "unsupported_action")


if __name__ == "__main__":
    unittest.main()


class TestWindowVerbsAndPrefer(unittest.TestCase):
    """窗口几何 / 元动词 / prefer 路由 / 缩放矩形解析。"""

    def setUp(self) -> None:
        from dv.app import App

        self.app = App.from_config("config.json")

    def test_drag_routes_only_to_ad(self) -> None:
        self.assertEqual(self.app.router.candidates("drag"), ["ad"])

    def test_zoom_only_cua(self) -> None:
        self.assertEqual(self.app.router.candidates("zoom"), ["cua"])

    def test_move_window_candidates_include_ad(self) -> None:
        self.assertIn("ad", self.app.router.candidates("move_window"))

    def test_rect_parses_string_list_dict(self) -> None:
        from dv.providers.cua import _rect

        self.assertEqual(_rect("10,10,200,100"), (10.0, 10.0, 210.0, 110.0))
        self.assertEqual(_rect([0, 0, 50, 60]), (0.0, 0.0, 50.0, 60.0))
        self.assertEqual(_rect({"x": 5, "y": 5, "w": 10, "h": 10}), (5.0, 5.0, 15.0, 15.0))

    def test_rect_rejects_bad_input(self) -> None:
        from dv.providers.cua import _Missing, _rect

        with self.assertRaises(_Missing):
            _rect("1,2,3")

    def test_cua_session_label_rotates(self) -> None:
        from dv.providers.cua import CuaDriverProvider

        prov = CuaDriverProvider(exe="cua-driver.exe", session="dvtest")
        first = prov.session
        prov._rotate_session()
        self.assertNotEqual(prov.session, first)
        self.assertTrue(prov.session.startswith("dvtest"))

    def test_frame_verify_reads_bounds(self) -> None:
        from dv.app import App  # noqa: F401
        from dv.app import CallContext
        from dv.provider import ProviderResult

        class LP:
            name = "fake"

            def __init__(self, bounds: dict) -> None:
                self.bounds = bounds

            def call(self, verb, args):
                return ProviderResult(ok=True, data={"value": [{"id": "w-1", "app_name": "x.exe", "bounds": self.bounds}]})

        ctx = CallContext(verb="move_window", args={"window_id": "w-1", "x": 100, "y": 200})
        c_ok = self.app._verify_frame(ctx, LP({"x": 100, "y": 200, "width": 10, "height": 10}))
        self.assertTrue(c_ok[0]["pass"])
        c_bad = self.app._verify_frame(ctx, LP({"x": 0, "y": 0, "width": 10, "height": 10}))
        self.assertFalse(c_bad[0]["pass"])

    def test_provider_install_verifies_manifest(self) -> None:
        res = self.app.call("provider.install", provider="ad")
        self.assertTrue(res["ok"], res.get("error"))
        data = res["observed"]["data"]
        self.assertTrue(data["version_ok"])
        self.assertTrue(all(f["sha256_ok"] for f in data["files"]))

    def test_ad_list_surfaces_rejects_window_id(self) -> None:
        from dv.errors import VerbError
        from dv.providers.ad import _b_list_surfaces

        with self.assertRaises(VerbError):
            _b_list_surfaces(None, {"window_id": "w-1"})

    def test_close_app_builder_uses_positional_app(self) -> None:
        # 实测：--app / --window-id 都是 unexpected argument，只能位置参数
        from dv.errors import VerbError
        from dv.providers.ad import _b_close_app

        self.assertEqual(_b_close_app(None, {"app": "notepad.exe"}), ["close-app", "notepad.exe"])
        self.assertEqual(_b_close_app(None, {"app": "x.exe", "force": True}), ["close-app", "x.exe", "--force"])
        with self.assertRaises(VerbError):
            _b_close_app(None, {})


class TestAnchorMerge(unittest.TestCase):
    """find/query 是部分结果：注册必须追加，不能覆盖 snapshot 注册的锚。"""

    def setUp(self) -> None:
        self.store = AnchorStore()

    @staticmethod
    def rec(handle: str, name: str, role: str = "button") -> ElementRecord:
        return ElementRecord(handle=handle, role=role, name=name, parent_path=("window", "group"))

    def test_partial_register_keeps_previous_anchors(self) -> None:
        a, b = self.rec("@s1:e1", "保存"), self.rec("@s1:e2", "取消")
        refs = self.store.register_snapshot("ad", [a, b])
        self.assertEqual(len(refs), 2)
        # find 命中一个不相干元素：merge
        new = self.rec("@s2:e5", "刷新")
        fresh = self.store.register_snapshot("ad", [new], merge=True)

        self.assertEqual([r.ref for r in fresh], [new.anchor], "只回本次命中的 ref")
        for rec in (a, b, new):  # 三个锚都能解析
            self.assertEqual(self.store.resolve("ad", rec.anchor).handle, rec.handle)

    def test_full_register_still_replaces(self) -> None:
        a = self.rec("@s1:e1", "保存")
        self.store.register_snapshot("ad", [a])
        self.store.register_snapshot("ad", [self.rec("@s2:e9", "确定")])  # snapshot 整棵树
        with self.assertRaises(VerbError) as ctx:
            self.store.resolve("ad", a.anchor)
        self.assertEqual(ctx.exception.code, "stale_ref")

    def test_merge_with_duplicate_anchor_becomes_ambiguous(self) -> None:
        a = self.rec("@s1:e1", "删除")
        self.store.register_snapshot("ad", [a])
        self.store.register_snapshot(
            "ad", [self.rec("@s2:e1", "删除"), self.rec("@s2:e2", "删除")], merge=True
        )
        with self.assertRaises(VerbError) as ctx:
            self.store.resolve("ad", a.anchor)
        self.assertEqual(ctx.exception.code, "ambiguous_ref")

    def test_merge_unique_clears_previous_ambiguity(self) -> None:
        dup = [self.rec("@s1:e1", "删除"), self.rec("@s1:e2", "删除")]
        self.store.register_snapshot("ad", dup)
        with self.assertRaises(VerbError):
            self.store.resolve("ad", dup[0].anchor)
        one = self.rec("@s2:e7", "删除")
        self.store.register_snapshot("ad", [one], merge=True)
        self.assertEqual(self.store.resolve("ad", one.anchor).handle, "@s2:e7")


class TestInvalidArgs(unittest.TestCase):
    """少给参数是调用方问题，不能用 stale_ref / unsupported_action 糊过去。"""

    def setUp(self) -> None:
        from dv.providers.ad import AgentDesktopProvider

        self.prov = AgentDesktopProvider(exe=str(ROOT / "vendor/bin/ad/agent-desktop-win32-x64.exe"))

    def _code(self, verb: str, args: dict) -> str:
        try:
            res = self.prov.call(verb, args)
        except VerbError as exc:      # 构造器里直接抛的（argv 都拼不出来）
            return exc.code
        self.assertFalse(res.ok, f"{verb} 竟然成功了")
        return str(res.upstream_error).split(":", 1)[0]

    def test_type_without_ref_is_invalid_args(self) -> None:
        self.assertEqual(self._code("type", {"text": "hi"}), "invalid_args")

    def test_press_without_combo_is_invalid_args(self) -> None:
        self.assertEqual(self._code("press", {"window_id": "w-1"}), "invalid_args")

    def test_close_app_without_app_is_invalid_args(self) -> None:
        self.assertEqual(self._code("close_app", {}), "invalid_args")


class TestTypeRouting(unittest.TestCase):
    """type 无 ref → 点名 cua（ad 上游强制 <REF>）；有 ref 仍走 ad。"""

    def setUp(self) -> None:
        from dv.app import App as _App
        from dv.providers.fake import FakeProvider

        self._App = _App
        self.ad = FakeProvider(name="ad", capabilities={"type", "snapshot", "find"})
        self.ad.dispatch_ok("type")
        self.cua = FakeProvider(name="cua", capabilities={"type"})
        self.cua.dispatch_ok("type")
        self.app = self._App(
            registry=load_registry(), providers={"ad": self.ad, "cua": self.cua}, order=["ad", "cua"]
        )

    def test_type_without_ref_goes_to_cua(self) -> None:
        r = self.app.call("type", text="hi")
        self.assertTrue(r["ok"], r.get("error"))
        self.assertEqual(r["provider"], "cua")
        self.assertEqual([c[0] for c in self.cua.calls], ["type"])
        self.assertEqual(self.ad.calls, [])

    def test_type_with_ref_stays_on_ad(self) -> None:
        self.ad.with_elements("snapshot", [ElementRecord(handle="@s1:e1", role="textfield", name="输入")])
        ref = self.app.call("snapshot", window_id="w-1")["observed"]["refs"][0]["ref"]
        r = self.app.call("type", ref=ref, text="hi")
        self.assertTrue(r["ok"], r.get("error"))
        # 有 ref 时留在 ad：ref 的句柄是 per-provider 的，别跨 provider 乱用锚
        self.assertEqual(r["provider"], "ad")


class TestAdPressForeground(unittest.TestCase):
    """press 的落点校验：无 scope 不许替调用者猜前台，定向投递不依赖焦点。"""

    def setUp(self) -> None:
        from dv.providers.ad import AgentDesktopProvider

        self.prov = AgentDesktopProvider(exe=str(ROOT / "vendor/bin/ad/agent-desktop-win32-x64.exe"), headed=False)
        self.calls: list[list[str]] = []

        def fake_run(argv, timeout_s=None):
            self.calls.append(list(argv))
            if list(argv) == ["list-windows"]:
                return {"ok": True, "data": {"value": [
                    {"id": "w-111", "app_name": "Hermes.exe", "title": "Hermes", "is_focused": True},
                    {"id": "w-222", "app_name": "notepad.exe", "title": "x.txt - 记事本", "is_focused": False},
                ]}}
            return {"ok": True, "data": {"action": "press_key"}}

        self.prov.run_json = fake_run

    def test_press_without_scope_is_refused(self) -> None:
        res = self.prov.call("press", {"combo": "ctrl+a"})
        self.assertFalse(res.ok)
        self.assertIn("needs_foreground", res.upstream_error or "")
        self.assertEqual(self.calls, [], "拒绝必须在发键之前，不能先发再报错")

    def test_press_foreground_optin_goes_global(self) -> None:
        res = self.prov.call("press", {"combo": "return", "foreground": True})
        self.assertTrue(res.ok, res.upstream_error)
        self.assertEqual(self.calls, [["press", "return"]])

    def test_press_window_id_is_targeted(self) -> None:
        res = self.prov.call("press", {"combo": "ctrl+a", "window_id": "w-222"})
        self.assertTrue(res.ok, res.upstream_error)
        self.assertEqual(self.calls, [["press", "--window-id", "w-222", "ctrl+a"]])

    def test_press_app_is_targeted(self) -> None:
        res = self.prov.call("press", {"combo": "ctrl+t", "app": "notepad.exe"})
        self.assertTrue(res.ok, res.upstream_error)
        self.assertEqual(self.calls, [["press", "--app", "notepad.exe", "ctrl+t"]])


class TestAdPressHeadedForegroundCheck(unittest.TestCase):
    """headed（物理按键）下前台与目标不一致：一次键都不许发。"""

    def setUp(self) -> None:
        from dv.providers.ad import AgentDesktopProvider

        self.prov = AgentDesktopProvider(exe=str(ROOT / "vendor/bin/ad/agent-desktop-win32-x64.exe"), headed=True)
        self.calls: list[list[str]] = []

        def fake_run(argv, timeout_s=None):
            self.calls.append(list(argv))
            if list(argv) == ["list-windows"]:
                return {"ok": True, "data": {"value": [
                    {"id": "w-111", "app_name": "Hermes.exe", "title": "Hermes", "is_focused": True},
                    {"id": "w-222", "app_name": "notepad.exe", "title": "x.txt - 记事本", "is_focused": False},
                ]}}
            return {"ok": True, "data": {"action": "press_key"}}

        self.prov.run_json = fake_run

    def test_mismatched_window_id_returns_needs_foreground(self) -> None:
        res = self.prov.call("press", {"combo": "ctrl+a", "window_id": "w-222"})
        self.assertFalse(res.ok)
        self.assertIn("needs_foreground", res.upstream_error or "")
        self.assertEqual(self.calls, [["list-windows"]], "只许读一次前台，不许发键")

    def test_matching_app_is_allowed(self) -> None:
        res = self.prov.call("press", {"combo": "ctrl+a", "app": "Hermes.exe"})
        self.assertTrue(res.ok, res.upstream_error)
        self.assertEqual(self.calls, [["list-windows"], ["press", "--app", "Hermes.exe", "ctrl+a", "--headed"]])

