#!/usr/bin/env python3
"""探针：`paste_text`——剪贴板粘贴走通，中文不掉字（微信实测）。

为什么要这个动词：cua 的 SendInput 直接打中文**会掉字**（实测 "微信通道实测" → "信通"），
剪贴板粘贴不走键盘映射，中文原样进去。代价：会覆盖剪贴板；粘贴本身不可回读，
要确认就带 `contains`（走 read_text 的 OCR）。

跑法：
  python tools/probe_paste_text.py            # 找微信窗口，按窗口比例估算输入框位置
  python tools/probe_paste_text.py --xy 668,589   # 明确给输入框的绝对屏幕坐标
  python tools/probe_paste_text.py --app notepad.exe   # 换别的目标（前提：输入框已聚焦）

安全：只粘贴 + 校验 + 清空，**不发送**（不按回车、不点发送按钮）。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dv.app import App  # noqa: E402

MARK = "dv 粘贴通道实测 2026"


def windows(app: App) -> list[dict]:
    return ((app.call("list_windows").get("observed") or {}).get("data") or {}).get("value") or []


def main() -> int:
    app = App.from_config(ROOT / "config.json")
    want = "weixin"
    for i, a in enumerate(sys.argv):
        if a == "--app" and i + 1 < len(sys.argv):
            want = sys.argv[i + 1].lower()
    win = next((w for w in windows(app) if want in str(w.get("app_name") or "").lower()), None)
    if not win:
        print(f"没找到 {want} 窗口")
        return 1

    xy = None
    for i, a in enumerate(sys.argv):
        if a == "--xy" and i + 1 < len(sys.argv):
            x, y = sys.argv[i + 1].split(",")
            xy = [int(x), int(y)]
    if xy is None:
        b = win.get("bounds") or {}
        # 输入框大致在窗口右下：横向 3/4、纵向 9/10（微信 4.x 实测布局）
        xy = [int(b.get("x", 0) + b.get("width", 0) * 0.74),
              int(b.get("y", 0) + b.get("height", 0) * 0.90)]
    print(f"窗口 {win['id']} {win.get('app_name')} | 点击点 {xy}")

    t0 = time.perf_counter()
    r = app.call("paste_text", text=MARK, window_id=win["id"], click_at=xy, contains="2026")
    dt = time.perf_counter() - t0
    code = (r.get("error") or {}).get("code")
    data = (r.get("observed") or {}).get("data") or {}
    print(f"paste_text {dt:.2f}s ok={r.get('ok')} verified={r.get('verified')} "
          f"verify={r.get('extras', {}).get('verify')} code={code}")
    print("  data:", {k: data.get(k) for k in ("clipboard_chars", "click_at", "paste", "ocr")})

    ok = bool(r.get("ok")) and r.get("verified") is True
    if not ok:
        print("  文本（回执里没有，需人工看）：", (r.get("error") or {}).get("message", "")[:200])

    # 清空，不发送
    cua = app.providers.get("cua")
    if cua is not None:
        cua.call("press", {"combo": "ctrl+a", "window_id": win["id"], "foreground": True})
        cua.call("press", {"combo": "BackSpace", "window_id": win["id"], "foreground": True})
    print("结论:", "通过（中文无掉字，OCR 已确认）" if ok else "未通过")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
