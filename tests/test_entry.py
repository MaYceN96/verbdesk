"""入口层测试：协议、目录、会话隔离、超时。不需要真桌面。"""
from __future__ import annotations

import json
import time
import unittest

from dv.entry.mcp import Entry, _sid
from dv.registry import load_registry

RECEIPT = {
    "ok": True,
    "verified": True,
    "verb": "list_windows",
    "provider": "ad",
    "observed": {"data": {"windows": []}},
    "error": None,
}


class FakeApp:
    """只实现 Entry 用到的那点表面：registry + call。"""

    def __init__(self) -> None:
        self.registry = load_registry()
        self.calls: list[tuple[str, dict]] = []
        self.delay = 0.0

    def call(self, verb: str, **args):
        self.calls.append((verb, args))
        if self.delay:
            time.sleep(self.delay)
        return {**RECEIPT, "verb": verb}


def _req(method: str, params: dict | None = None, rid: int = 1) -> dict:
    out: dict = {"jsonrpc": "2.0", "method": method, "id": rid}
    if params is not None:
        out["params"] = params
    return out


class TestEntryProtocol(unittest.TestCase):
    def setUp(self) -> None:
        self.app = FakeApp()
        self.entry = Entry(self.app, caller="tester")

    def test_initialize_echoes_protocol_version(self) -> None:
        resp = self.entry.handle(_req("initialize", {"protocolVersion": "2025-06-18"}))
        assert resp is not None
        self.assertEqual(resp["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(resp["result"]["serverInfo"]["name"], "desktop-verbs")
        self.assertIn("tools", resp["result"]["capabilities"])

    def test_tools_list_has_exactly_two(self) -> None:
        resp = self.entry.handle(_req("tools/list"))
        assert resp is not None
        names = [t["name"] for t in resp["result"]["tools"]]
        self.assertEqual(names, ["dv", "dv_verbs"])
        schema = resp["result"]["tools"][0]["inputSchema"]
        self.assertEqual(schema["required"], ["verb"])

    def test_initialized_notification_is_silent(self) -> None:
        self.assertIsNone(self.entry.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_ping(self) -> None:
        resp = self.entry.handle(_req("ping"))
        assert resp is not None
        self.assertEqual(resp["result"], {})

    def test_unknown_method_is_rpc_error(self) -> None:
        resp = self.entry.handle(_req("resources/list"))
        assert resp is not None
        self.assertEqual(resp["error"]["code"], -32601)

    def test_parse_guard_unknown_tool(self) -> None:
        resp = self.entry.handle(_req("tools/call", {"name": "shell", "arguments": {}}))
        assert resp is not None
        self.assertEqual(resp["error"]["code"], -32603)


class TestEntryTools(unittest.TestCase):
    def setUp(self) -> None:
        self.app = FakeApp()
        self.entry = Entry(self.app, caller="tester")

    def _payload(self, name: str, args: dict) -> tuple[dict, bool]:
        resp = self.entry.handle(_req("tools/call", {"name": name, "arguments": args}))
        assert resp is not None
        res = resp["result"]
        return json.loads(res["content"][0]["text"]), bool(res.get("isError"))

    def test_dv_verbs_lists_all(self) -> None:
        payload, is_err = self._payload("dv_verbs", {})
        self.assertFalse(is_err)
        self.assertEqual(payload["count"], len(self.app.registry))

    def test_dv_verbs_chinese_query(self) -> None:
        payload, _ = self._payload("dv_verbs", {"query": "输入"})
        ids = {v["verb"] for v in payload["verbs"]}
        self.assertIn("set_value", ids)
        self.assertIn("type", ids)

    def test_dv_verbs_group_filter_and_verbose(self) -> None:
        payload, _ = self._payload("dv_verbs", {"group": "window", "verbose": True})
        self.assertTrue(payload["verbs"])
        self.assertTrue(all(v["group"] == "window" for v in payload["verbs"]))
        self.assertIn("params", payload["verbs"][0])
        self.assertIn("providers", payload["verbs"][0])

    def test_dv_injects_scoped_session(self) -> None:
        payload, is_err = self._payload("dv", {"verb": "list_windows"})
        self.assertFalse(is_err)
        self.assertTrue(payload["ok"])
        verb, args = self.app.calls[-1]
        self.assertEqual(verb, "list_windows")
        self.assertEqual(args["session"], "tester__main")
        self.assertNotIn("/", args["session"])

    def test_dv_keeps_caller_session_namespace(self) -> None:
        self._payload("dv", {"verb": "list_windows", "args": {"session": "shot-1"}})
        self.assertEqual(self.app.calls[-1][1]["session"], "tester__shot-1")

    def test_dv_rejects_unknown_verb_without_calling(self) -> None:
        payload, is_err = self._payload("dv", {"verb": "reboot"})
        self.assertTrue(is_err)
        self.assertEqual(payload["error"]["code"], "unsupported_action")
        self.assertEqual(self.app.calls, [])

    def test_dv_requires_verb(self) -> None:
        payload, is_err = self._payload("dv", {})
        self.assertTrue(is_err)
        self.assertIn("verb", payload["error"]["message"])

    def test_dv_accepts_flat_args(self) -> None:
        # 有的模型会把参数平铺而不是塞进 args
        self._payload("dv", {"verb": "list_windows", "app": "explorer.exe"})
        self.assertEqual(self.app.calls[-1][1].get("app"), "explorer.exe")

    def test_timeout_returns_receipt(self) -> None:
        self.app.delay = 0.5
        self.entry.timeout_s = 0.05
        payload, is_err = self._payload("dv", {"verb": "list_windows"})
        self.assertTrue(is_err)
        self.assertEqual(payload["error"]["code"], "unsupported_action")
        self.assertIn("超时", payload["error"]["message"])


class TestSessionId(unittest.TestCase):
    def test_sanitizes_illegal_chars(self) -> None:
        # 实测：ad 的 --session 带 / 直接 INVALID_ARGS，所以必须净化
        self.assertEqual(_sid("a/b c"), "a_b_c")
        self.assertEqual(_sid("../../etc"), "etc")
        self.assertEqual(_sid(""), "main")
        self.assertEqual(len(_sid("x" * 100)), 30)


if __name__ == "__main__":
    unittest.main()
