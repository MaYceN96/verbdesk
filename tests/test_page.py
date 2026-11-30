"""page_prepare 的 strategy：对象是上游唯一接受的形态。

上游 schema 只吃 `{"kind": ...}`；字符串会被拒，报成 cua 退出码 1，唯一线索是报错里
那句 `strategy.kind=existing_profile`。这里把归一和拒绝都放在 dv 层，别让它流到上游。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dv.providers.cua import STRATEGY_KINDS, CuaDriverProvider, _strategy  # noqa: E402


class TestStrategyNormalization(unittest.TestCase):
    def test_known_kinds(self) -> None:
        self.assertEqual(STRATEGY_KINDS, {"existing_profile", "isolated_new", "isolated_named"})

    def test_string_shorthand_becomes_object(self) -> None:
        self.assertEqual(_strategy({"strategy": "existing_profile"}), ({"kind": "existing_profile"}, None))
        self.assertEqual(_strategy({"strategy": "isolated_new"}), ({"kind": "isolated_new"}, None))

    def test_object_passes_through(self) -> None:
        given = {"kind": "existing_profile", "profile_dir": "/tmp/x"}
        self.assertEqual(_strategy({"strategy": given}), (given, None))

    def test_absent_strategy_is_not_an_error(self) -> None:
        self.assertEqual(_strategy({}), (None, None))

    def test_unknown_string_is_rejected_with_the_valid_set(self) -> None:
        obj, why = _strategy({"strategy": "reuse"})
        self.assertIsNone(obj)
        self.assertIn("isolated_new", why)
        self.assertIn("existing_profile", why)

    def test_unknown_kind_inside_object_is_rejected(self) -> None:
        obj, why = _strategy({"strategy": {"kind": "reuse"}})
        self.assertIsNone(obj)
        self.assertIn("reuse", why)

    def test_wrong_type_is_rejected(self) -> None:
        obj, why = _strategy({"strategy": 42})
        self.assertIsNone(obj)
        self.assertIn("int", why)


class TestPagePreparePayload(unittest.TestCase):
    """_page 必须在发给上游之前把 strategy 归一成对象。"""

    def _provider(self) -> tuple[CuaDriverProvider, dict]:
        prov = CuaDriverProvider(exe="cua-driver.exe", socket=None)
        seen: dict = {}

        def fake_run_json(argv, timeout_s=None):  # noqa: ANN001 - 对齐 run_json 签名
            import json as _json

            payload = next((a for a in argv if a.startswith("{")), "{}")   # argv: call <tool> <json> [--socket ..]
            seen.update(_json.loads(payload))
            return {"data": {}}

        prov.run_json = fake_run_json  # type: ignore[assignment]
        return prov, seen

    def test_string_strategy_reaches_upstream_as_object(self) -> None:
        prov, seen = self._provider()
        res = prov._page("page_prepare", {"pid": 1234, "window_id": 5678, "strategy": "existing_profile"})
        self.assertTrue(res.ok, res.upstream_error)
        self.assertEqual(seen["strategy"], {"kind": "existing_profile"})

    def test_existing_profile_requires_exact_window_id(self) -> None:
        prov, seen = self._provider()
        res = prov._page("page_prepare", {"pid": 1234, "strategy": "existing_profile"})
        self.assertFalse(res.ok)
        self.assertIn("window_id", res.upstream_error or "")
        self.assertEqual(seen, {}, "非法参数不该发到上游")

    def test_bad_strategy_never_reaches_upstream(self) -> None:
        prov, seen = self._provider()
        res = prov._page("page_prepare", {"pid": 1234, "window_id": 5678, "strategy": "reuse"})
        self.assertFalse(res.ok)
        self.assertIn("invalid_args", res.upstream_error or "")
        self.assertEqual(seen, {})


if __name__ == "__main__":
    unittest.main()
