"""文档与代码一致性：VERBS.md 必须是 registry 的生成物。"""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class TestGeneratedDocs(unittest.TestCase):
    def test_verbs_md_in_sync(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "gen_verbs_doc.py"), "--check"],
            capture_output=True,
            text=True,
            cwd=str(ROOT),
        )
        self.assertEqual(proc.returncode, 0, f"VERBS.md 与 registry 不同步：{proc.stdout}{proc.stderr}")

    def test_no_manual_edit_marker(self) -> None:
        text = (ROOT / "VERBS.md").read_text(encoding="utf-8")
        self.assertIn("生成物，别手改", text)


class TestPageParamTruth(unittest.TestCase):
    """页面动词的参数表必须是实现真正转发的键。

    历史上这张表是手写的，从没和 PAGE_MAP 对过：`binding`/`focus`/`gesture`/`option`/`dir`
    五个键全被写进文档，实现一个也不认（外加当时未实测的 page_pointer）。
    """

    # dv 层自有的参数名：内部映射成上游键（paths → files）
    DV_ALIASES = {"page_upload": {"paths"}}

    def test_page_params_are_accepted_by_impl(self) -> None:
        import sys
        sys.path.insert(0, str(ROOT))
        from dv.providers.cua import PAGE_MAP
        from dv.registry import load_registry

        reg = load_registry(ROOT / "verbs" / "registry.json")
        checked = 0
        for spec in reg.all():
            if spec.id not in PAGE_MAP:
                continue
            checked += 1
            accepted = set(PAGE_MAP[spec.id][1]) | self.DV_ALIASES.get(spec.id, set())
            dead = [p for p in spec.params if p not in accepted]
            self.assertEqual(dead, [], f"{spec.id} 的参数表里有实现不接受的键：{dead}")
        self.assertGreaterEqual(checked, 10, "页面动词一个都没核对到")

    def test_no_pseudo_params(self) -> None:
        import sys
        sys.path.insert(0, str(ROOT))
        from dv.registry import load_registry

        reg = load_registry(ROOT / "verbs" / "registry.json")
        # 只看页面动词：`ref|xy` 这类简写在鼠标动词里是合理的（ref 或坐标二选一）
        bad = [
            (v.id, p) for v in reg.all() if v.id.startswith("page_")
            for p in v.params if ("|" in p or not p.strip())
        ]
        self.assertEqual(bad, [], f"参数表里不允许出现 `a|b` 这种伪参数：{bad}")


if __name__ == "__main__":
    unittest.main()
