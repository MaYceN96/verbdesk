#!/usr/bin/env python3
"""探针：`close_app` 优雅关闭超时时，错误码必须是 `timeout` 而不是 `unsupported_action`
（契约 C11）。

靶子：tkinter 窗口，把 WM_DELETE_WINDOW 绑成空操作 —— 优雅关闭永远不成功，
上游实测 5.06s 后回 `{"code":"TIMEOUT","message":"Operation exceeded its deadline"}`。

跑：python tools/probe_close_timeout.py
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
TARGET = ROOT / ".state" / "ignore_close.pyw"
SOURCE = '''import tkinter as tk
root = tk.Tk()
root.title("dv-ignore-close")
root.geometry("320x160")
root.protocol("WM_DELETE_WINDOW", lambda: None)
root.mainloop()
'''


def pythonw() -> str:
    cand = Path(sys.executable).with_name("pythonw.exe")
    return str(cand if cand.exists() else sys.executable)


def main() -> int:
    TARGET.parent.mkdir(exist_ok=True)
    TARGET.write_text(SOURCE, encoding="utf-8")
    proc = subprocess.Popen([pythonw(), str(TARGET)], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=NO_WINDOW)
    time.sleep(2.5)
    app = App.from_config(ROOT / "config.json")

    rows = ((app.call("list_windows").get("observed") or {}).get("data") or {}).get("value") or []
    mine = [w for w in rows if str(w.get("app_name") or "").lower() == "pythonw.exe"]
    if len(mine) != 1:
        print(f"pythonw.exe 窗口数={len(mine)}，不唯一，放弃（避免关掉别人的窗口）")
        proc.kill()
        return 1
    print(f"靶子 {mine[0]['id']} title={mine[0].get('title')!r}")

    t0 = time.time()
    r = app.call("close_app", app="pythonw.exe")
    dt = time.time() - t0
    err = r.get("error") or {}
    print(f"close_app: ok={r.get('ok')} 耗时={dt:.2f}s code={err.get('code')}")
    print("message:", str(err.get("message"))[:220])

    still = [w for w in ((app.call("list_windows").get("observed") or {}).get("data") or {}).get("value") or []
             if str(w.get("app_name") or "").lower() == "pythonw.exe"]
    print(f"窗口还在={bool(still)}（忽略 WM_CLOSE，预期还在）")

    ok = (not r.get("ok")) and err.get("code") == "timeout" and "deadline" in str(err.get("message")).lower()
    proc.kill()
    print("结论:", "通过（timeout 且带上游原文）" if ok else "失败")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
