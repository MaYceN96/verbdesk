#!/usr/bin/env python3
"""探针：`read_text`（截图 + 本地 OCR）在本机可用，且能对「没有无障碍树的目标」做断言。

跑法：
  python tools/probe_read_text.py            # 用自建 Win32 EDIT 靶子（白底黑字，OCR 稳）
  python tools/probe_read_text.py --wechat   # 顺带在开着的微信窗口上读一遍

为什么靶子用原生 EDIT 而不是 WPF：WPF 深色主题 + 小字号，实测 OCR 会把
"ocrprobe4681" 读成 "dvQR"（连自己写的字都认不出）；白底黑字的 EDIT 才稳。
`read_text` 的能力边界就是这样：**大字号/高对比度画面可信，深色小字不可信**。

为什么要这个动词：Qt 的微信、部分 Electron/自绘界面 `snapshot` 回 0 个元素，
动作回执只能给 `effect:"unverifiable"`；唯一能确认「字进没进去」的是画面本身。
本机依赖：Tesseract（见 DEPENDENCIES.md）。
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dv.app import App  # noqa: E402

NO_WINDOW = 0x08000000
EDIT_TARGET = ROOT / "fixtures" / "win32_edit_target.pyw"
MARK = "ocrprobe4681"


def windows(app: App) -> list[dict]:
    return ((app.call("list_windows").get("observed") or {}).get("data") or {}).get("value") or []


def pythonw() -> str:
    cand = Path(sys.executable).with_name("pythonw.exe")
    return str(cand if cand.exists() else sys.executable)


def main() -> int:
    app = App.from_config(ROOT / "config.json")
    ok = True

    target = subprocess.Popen([pythonw(), str(EDIT_TARGET)], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              creationflags=NO_WINDOW)
    time.sleep(3.0)
    win = next((w for w in windows(app) if "dv-edit-host" in str(w.get("title") or "")), None)
    if not win:
        print("Win32 EDIT 靶子没起来")
        target.kill()
        return 1
    # 无 ref 的 type（向焦点输入）把标记打进 EDIT，再用 read_text 从画面里读回来
    typed = app.call("type", text=MARK, window_id=win["id"])
    print(f"[写入] ok={typed.get('ok')} provider={typed.get('provider')} "
          f"verify={typed.get('extras', {}).get('verify') if typed.get('ok') else (typed.get('error') or {}).get('code')}")

    t0 = time.perf_counter()
    r = app.call("read_text", window_id=win["id"], contains=MARK, lang="eng")
    dt = time.perf_counter() - t0
    data = (r.get("observed") or {}).get("data") or {}
    print(f"[OCR ] read_text {dt:.2f}s ok={r.get('ok')} provider={r.get('provider')} "
          f"found={data.get('found')} ocr_ms={data.get('elapsed_ms')} engine={data.get('engine')}")
    if not (r.get("ok") and data.get("found") is True):
        print("  文本（前 160）：", repr(str(data.get("text"))[:160]))
        ok = False
    target.kill()

    if "--wechat" in sys.argv:
        wechat = next((w for w in windows(app) if "weixin" in str(w.get("app_name") or "").lower()), None)
        if not wechat:
            print("[微信] 没开，跳过")
        else:
            snap = app.call("snapshot", window_id=wechat["id"])
            n = (snap.get("observed") or {}).get("ref_count")
            print(f"[微信] snapshot ref_count={n}（0 = 没有无障碍树，正是 read_text 的用武之地）")
            r2 = app.call("read_text", window_id=wechat["id"], lang="eng")
            d2 = (r2.get("observed") or {}).get("data") or {}
            text = str(d2.get("text") or "")
            print(f"[微信] ok={r2.get('ok')} chars={len(text)} ocr_ms={d2.get('elapsed_ms')}")
            if not (r2.get("ok") and text):
                ok = False

    print("结论:", "通过" if ok else "未通过")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
