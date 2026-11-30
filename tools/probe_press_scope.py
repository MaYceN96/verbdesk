#!/usr/bin/env python3
"""探针：press 的落点校验（契约 C05b·C05c）。

靶子 = `fixtures/state_app_wpf.ps1`（WPF，文本框 "dv 文本框"，独立 powershell 进程，跑完即关）。

跑：python tools/probe_press_scope.py

判据：
  1. 无 scope 的 press → `needs_foreground`，且目标文本框**内容不变**（一次键都没发）
  2. `press(window_id=目标)`，目标不在前台 → ok，键仍进目标（定向投递不依赖焦点）
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dv.app import App  # noqa: E402

NO_WINDOW = 0x08000000
FIXTURE = ROOT / "fixtures" / "state_app_wpf.ps1"


def launch() -> None:
    subprocess.Popen(
        ["powershell", "-NoProfile", "-STA", "-File", str(FIXTURE)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL, creationflags=NO_WINDOW,
    )


def cleanup() -> None:
    """只关自己的靶子：按窗口标题过滤的独立 powershell 进程。"""
    subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "Get-Process powershell | Where-Object { $_.MainWindowTitle -like '*dv-state-fixture*' } | Stop-Process -Force"],
        creationflags=NO_WINDOW, capture_output=True,
    )


def main() -> int:
    cleanup()
    time.sleep(0.5)
    launch()
    time.sleep(4.0)

    app = App.from_config(ROOT / "config.json")
    rows = ((app.call("list_windows").get("observed") or {}).get("data") or {}).get("value") or []
    target = next((w for w in rows if "dv-state-fixture" in str(w.get("title") or "")), None)
    if not target:
        print("靶子没起来；当前窗口：", [w.get("title") for w in rows][:8])
        cleanup()
        return 1
    wid = target["id"]
    print(f"靶子 {wid} is_focused={target.get('is_focused')}")

    refs = (app.call("snapshot", window_id=wid).get("observed") or {}).get("refs") or []
    tb = next((r for r in refs if r.get("name") == "dv 文本框"), None)
    if not tb:
        print("没找到文本框；refs：", [r.get("name") for r in refs][:20])
        cleanup()
        return 1
    ref = tb["ref"]
    app.call("set_value", ref=ref, value="AAA")

    ok = True
    r1 = app.call("press", combo="ctrl+a")
    after = (app.call("get", ref=ref, property="value").get("observed") or {}).get("data", {}).get("value")
    code = (r1.get("error") or {}).get("code")
    print(f"[1] 无 scope press: code={code} 文本框={after!r}")
    if code != "needs_foreground" or after != "AAA":
        ok = False

    for combo in ("ctrl+a", "delete"):
        r = app.call("press", combo=combo, window_id=wid)
        print(f"[2] press({combo}, window_id={wid}): ok={r.get('ok')} error={(r.get('error') or {}).get('code')}")
        ok = ok and bool(r.get("ok"))
    left = (app.call("get", ref=ref, property="value").get("observed") or {}).get("data", {}).get("value")
    print(f"[2] 文本框现在={left!r}（期望空串 = 键进了目标）")
    ok = ok and left == ""

    cleanup()
    print("结论:", "通过" if ok else "失败")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
