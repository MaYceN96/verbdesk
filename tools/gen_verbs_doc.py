#!/usr/bin/env python3
"""从 verbs/registry.json 生成 VERBS.md（唯一来源）。

用法:
    python tools/gen_verbs_doc.py            # 写 VERBS.md
    python tools/gen_verbs_doc.py --check    # 只校验 VERBS.md 是否与 registry 一致（CI 用）

规则：VERBS.md 是生成物，不要手改。要改动词表，改 registry.json。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REGISTRY = ROOT / "verbs" / "registry.json"
TARGET = ROOT / "VERBS.md"

GROUP_TITLES = {
    "provider": "provider（驱动层自检）",
    "read": "read（读结构/属性）",
    "act": "act（点击类）",
    "write": "write（写入类）",
    "state": "state（状态型控件）",
    "drag": "drag（拖拽）",
    "window": "window（窗口与壳层）",
    "notify": "notify（系统通知）",
    "clipboard": "clipboard（剪贴板）",
    "verify": "verify（等待与校验）",
    "session": "session（会话与轨迹）",
    "batch": "batch（批量与脚本）",
    "meta": "meta（元信息）",
    "page": "page（浏览器页面语义）",
}


def load() -> dict:
    with REGISTRY.open(encoding="utf-8") as fh:
        return json.load(fh)


def coverage(verbs: list[dict]) -> dict[str, dict[str, int]]:
    stats: dict[str, dict[str, int]] = {}
    for v in verbs:
        for prov, impl in v["map"].items():
            s = stats.setdefault(prov, {"full": 0, "partial": 0, "none": 0})
            if impl is None:
                s["none"] += 1
            elif "(" in impl or "/" in impl or "+" in impl:
                s["partial"] += 1
            else:
                s["full"] += 1
    return stats


def render(data: dict) -> str:
    verbs = data["verbs"]
    providers = data["providers"]
    stats = coverage(verbs)
    total = len(verbs)
    out: list[str] = []

    out.append("# 动词表（VERBS）")
    out.append("")
    out.append("> **生成物，别手改。** 来源 `verbs/registry.json`，由 `tools/gen_verbs_doc.py` 生成。")
    out.append(f"> 本版：{data.get('updated', '')}　动词总数：**{total}**")
    out.append("")
    out.append("这一张表就是对外唯一的命名。云 agent 只见动词，不见 provider；"
               "provider 的名字只出现在配置文件和 `PROVIDERS.md` 里。")
    out.append("")

    out.append("## 覆盖总览")
    out.append("")
    out.append("| provider | 版本 | 许可 | 完整实现 | 部分/折算实现 | 缺 |")
    out.append("|---|---|---|---|---|---|")
    for key, st in stats.items():
        p = providers.get(key, {})
        out.append(
            f"| `{key}` = {p.get('name', key)} | {p.get('pinned', '?')} | {p.get('license', '?')} "
            f"| {st['full']} | {st['partial']} | {st['none']} |"
        )
    out.append("")
    out.append("“部分/折算”= 上游没有同名能力，需要用别的参数组合或语义近似实现；"
               "这类动词必须在 `CONTRACTS.md` 里有用例，否则不算通过。")
    out.append("")

    order = [g for g in GROUP_TITLES if any(v["group"] == g for v in verbs)]
    seen = set(order)
    order += sorted({v["group"] for v in verbs} - seen)

    out.append("## 分组计数")
    out.append("")
    out.append("| 组 | 动词数 |")
    out.append("|---|---|")
    for g in order:
        n = sum(1 for v in verbs if v["group"] == g)
        out.append(f"| {GROUP_TITLES.get(g, g)} | {n} |")
    out.append("")

    for g in order:
        rows = [v for v in verbs if v["group"] == g]
        out.append(f"## {GROUP_TITLES.get(g, g)}")
        out.append("")
        out.append("| 动词 | 作用 | 参数 | 返回 | agent-desktop | cua-driver |")
        out.append("|---|---|---|---|---|---|")
        for v in rows:
            params = ", ".join(f"`{p}`" for p in v["params"]) or "—"
            ad = v["map"].get("ad")
            cua = v["map"].get("cua")
            ad_s = "—" if ad is None else f"`{ad}`"
            cua_s = "—" if cua is None else f"`{cua}`"
            out.append(f"| **`{v['id']}`** | {v['summary']} | {params} | {v['returns']} | {ad_s} | {cua_s} |")
        out.append("")

    out.append("---")
    out.append("")
    out.append("## 命名约定")
    out.append("")
    out.append("| 规则 | 说明 |")
    out.append("|---|---|")
    out.append("| 动词一律小写 + 下划线 | `set_value` 不是 `setValue` |")
    out.append("| 页面动词统一 `page_` 前缀 | 桌面动作与页面动作永不混名 |")
    out.append("| 参数里 `ref` 一律指本项目的 ref | 不是上游的 `ref_id`/`element_token`/`element_index` |")
    out.append("| `ref|xy` 表示二选一寻址 | 语义优先，坐标是兜底 |")
    out.append("| 返回 `receipt` 的动词 | 必须带 `ok` / `verified` / `checks` / `observed` / `result` / `contract_version` 六个顶层字段；动作动词 `ok:true` 且 `verified:false` 视为**未完成**（读动词 `read_text`/`shell_status`/`shell_jobs` 除外） |")
    out.append("")
    out.append("## 迁移与操作说明（v0.5）")
    out.append("")
    out.append("- **shell 退出码变更**：非 0 退出码现返回 `ok:true` + `result.exit_code`（不再报 `nonzero_exit`）；**判断命令成败看 `result.exit_code`，不看 `ok`**。")
    out.append("- **下载能力说明（`page_download` 已删除）**：")
    out.append("  1. **shell 接不住的下载**：POST、blob、脚本生成的下载没有直接 URL，shell 下不了。")
    out.append("  2. **shell 下载可用浏览器登录态，读写不另设限**：shell 提权本身已设计授权，授权后可直接使用。")
    out.append("  3. **操作注意**：浏览器开着时可能锁住或加密 cookie 存储，读不到如实报告；写 profile 前先关浏览器。")
    out.append("")
    return "\n".join(out) + "\n"


def main() -> int:
    data = load()
    text = render(data)
    if "--check" in sys.argv:
        current = TARGET.read_text(encoding="utf-8") if TARGET.exists() else ""
        if current != text:
            print("VERBS.md 与 registry.json 不一致，请重新生成", file=sys.stderr)
            return 1
        print("VERBS.md 与 registry 一致")
        return 0
    TARGET.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {TARGET} ({len(data['verbs'])} verbs)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
