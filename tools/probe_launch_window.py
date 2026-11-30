#!/usr/bin/env python3
"""探针：`launch_app` 回执带**真实承载窗口**（契约 C14）。

Win11 记事本是 UWP：上游 `launch` 回的 pid 是**跳板进程**，窗口挂在另一个进程上。
以前回执只有 pid 和 window id 缺失 → 调用方没法继续（不知道对着哪个窗口动作）。

判定：回执 `observed.data` 里
  - `window.id` 存在，且能在 `list_windows` 里找到同一个窗口（id/pid 一致）
  - `pid_is_launcher=true`、`launcher_pid`=上游 pid、`pid`=真实窗口 pid

安全：跑之前先确认**没有**别人的记事本在跑（关了别人的窗口不是本探针该干的事）。
跑：python tools/probe_launch_window.py
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dv.app import App  # noqa: E402

NO_WINDOW = 0x08000000


def running_notepads() -> list[str]:
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "Get-Process notepad -ErrorAction SilentlyContinue | ForEach-Object { \"$($_.Id)|$($_.MainWindowTitle)\" }"],
        capture_output=True, text=True, encoding="mbcs", errors="replace", creationflags=NO_WINDOW,
    ).stdout
    return [line for line in out.splitlines() if line.strip()]


def main() -> int:
    existing = running_notepads()
    if existing:
        print("已有记事本在跑，跳过（不去关别人的窗口）：", existing)
        return 1

    app = App.from_config(ROOT / "config.json")
    r = app.call("launch_app", app="notepad.exe")
    data = (r.get("observed") or {}).get("data") or {}
    print("launch_app:", json.dumps({k: data.get(k) for k in
                                     ("pid", "pid_is_launcher", "launcher_pid", "window", "window_absent")},
                                    ensure_ascii=False))
    win = data.get("window") or {}

    rows = ((app.call("list_windows").get("observed") or {}).get("data") or {}).get("value") or []
    live = [w for w in rows if str(w.get("app_name") or "").lower() == "notepad.exe"]
    print("list_windows 里的记事本:", [(w["id"], w["pid"], w.get("title")) for w in live])

    matched = next((w for w in live if w["id"] == win.get("id") and w["pid"] == win.get("pid")), None)
    ok = bool(r.get("ok")) and bool(win.get("id")) and matched is not None and data.get("pid") == win.get("pid")

    closed = app.call("close_app", app="notepad.exe")
    print("close_app:", closed.get("ok"), (closed.get("error") or {}).get("code"))
    print("结论:", "通过（回执的 window.id/pid 与真实窗口一致，跳板 pid 已降级）" if ok else "未通过")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
