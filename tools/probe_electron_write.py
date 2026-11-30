#!/usr/bin/env python3
"""探针：Electron 界面写入不能误报 stale_ref、更不能重试（契约 C15）。

现象：写 Hermes 输入框，`set_value` 回 `stale_ref`，但**文字其实已经进去了**；
`get` 用同一个 ref 也报 stale_ref。调用方按 stale_ref 重试 → 重复输入。

根因（实测）：
- Electron/Chromium 的输入框：字进了 DOM，但 `ValuePattern` 读不到 → 上游返回
  `ACTION_FAILED: Post-action state does not match the requested change`。
- 适配层把 `ACTION_FAILED` 一刀切成 `stale_ref`（且标可重试）→ **自动重试 = 第二次输入**。
- 重试路径还会 `store.invalidate(ref)`，于是调用方手里的 ref 全废 → 后面 `get` 也 stale_ref。

修法：这条映射成 `verify_failed`（不可重试），错误 details 带 `delivered:true` / `retry:"unsafe"`，
且不再作废 ref。

跑：
  python tools/probe_electron_write.py             # 用搜索框（安全，不改你的草稿）
  python tools/probe_electron_write.py --composer  # 用消息输入框（会写进去，末尾 ctrl+z 撤回）
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dv.app import App  # noqa: E402


def pick_window(app: App) -> dict | None:
    rows = ((app.call("list_windows").get("observed") or {}).get("data") or {}).get("value") or []
    return next((w for w in rows if "hermes" in str(w.get("app_name") or "").lower()), None)


def main() -> int:
    composer = "--composer" in sys.argv
    app = App.from_config(ROOT / "config.json")
    win = pick_window(app)
    if not win:
        print("没找到 Hermes 窗口（本探针要的是 Electron 界面）")
        return 1
    print(f"窗口 {win['id']} {win.get('app_name')} | {win.get('title')}")

    refs = (app.call("snapshot", window_id=win["id"]).get("observed") or {}).get("refs") or []
    fields = [r for r in refs if r.get("role") == "textfield"]
    print("textfield:", [(r["ref"], r.get("name")) for r in fields])
    wanted = "消息" if composer else "搜索"
    target = next((r for r in fields if wanted in str(r.get("name") or "")), None)
    if not target:
        print(f"没找到名字含「{wanted}」的输入框")
        return 1

    r = app.call("set_value", ref=target["ref"], value="dv-probe9")
    code = (r.get("error") or {}).get("code")
    details = (r.get("error") or {}).get("details") or {}
    print("set_value:", r.get("ok"), code, "extras=", r.get("extras"))
    print("  details:", json.dumps(details, ensure_ascii=False)[:240])

    g = app.call("get", ref=target["ref"], property="value")
    print("get 同一 ref:", g.get("ok"), (g.get("error") or {}).get("code"))

    ok = True
    # 1) 错误码不许是 stale_ref
    if code == "stale_ref":
        print("  ✗ 仍误报 stale_ref")
        ok = False
    # 2) 若判 verify_failed，必须告诉调用方「已送达、别重试」
    if code == "verify_failed":
        if not (details.get("delivered") is True and details.get("retry") == "unsafe"):
            print("  ✗ verify_failed 没带 delivered/retry 提示")
            ok = False
    # 3) 不许重试（extras.attempts 只能是 1；写出错时没有 extras 说明一次就放弃了）
    attempts = (r.get("extras") or {}).get("attempts")
    if attempts not in (None, 1):
        print(f"  ✗ 发生了重试 attempts={attempts}")
        ok = False
    # 4) ref 必须还有效（get 不能 stale_ref）
    if (g.get("error") or {}).get("code") == "stale_ref":
        print("  ✗ get 同一 ref 报 stale_ref（ref 被我们自己的重试路径作废了）")
        ok = False

    # 清理：搜索框写空；输入框用 ctrl+z 撤回（实测有效）
    if composer:
        app.call("press", combo="ctrl+z", window_id=win["id"])
    else:
        app.call("set_value", ref=target["ref"], value="")
    print("结论:", "通过（不误报 stale_ref、不重试、ref 仍有效）" if ok else "未通过")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
