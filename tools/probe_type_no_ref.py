#!/usr/bin/env python3
"""探针：`type` 不带 ref（向焦点输入），两条路径都要对（契约 C12）。

以前：`type` 无 ref 直接拼不出 argv，ad 抛 `stale_ref「缺少已解析的 provider 句柄」`
—— 调用方会以为自己手上的 ref 过期了，其实根本没给 ref。

现在：无 ref 时点名 cua（`type_text` 有 pid 级路径：PostMessage(WM_CHAR) 到目标进程的
焦点控件，不抢焦点）。能不能成由目标类型决定，不成也如实说：
  A. 原生 Win32 EDIT（fixtures/win32_edit_target.pyw）→ 成功，读回文本
  B. WPF/XAML 文本框（fixtures/state_app_wpf.ps1）→ `needs_foreground`（XAML 不吃 WM_CHAR，
     要么给 element_token 用 set_value，要么允许前台）

前提：cua daemon 在跑（`python tools/cua_daemon.py start`）。
跑：python tools/probe_type_no_ref.py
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
WPF_TARGET = ROOT / "fixtures" / "state_app_wpf.ps1"


def pythonw() -> str:
    cand = Path(sys.executable).with_name("pythonw.exe")
    return str(cand if cand.exists() else sys.executable)


def windows(app: App) -> list[dict]:
    return ((app.call("list_windows").get("observed") or {}).get("data") or {}).get("value") or []


def cleanup() -> None:
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    "Get-Process powershell | Where-Object { $_.MainWindowTitle -like '*dv-state-fixture*' } | Stop-Process -Force"],
                   creationflags=NO_WINDOW, capture_output=True)


def main() -> int:
    app = App.from_config(ROOT / "config.json")
    health = app.health().get("cua") or {}
    if not health.get("ok"):
        print("cua daemon 没在跑（先 python tools/cua_daemon.py start）：", health.get("error"))
        return 1

    # ---------- A. Win32 EDIT：无 ref 的 type 应该成功 ----------
    edit_proc = subprocess.Popen([pythonw(), str(EDIT_TARGET)], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 creationflags=NO_WINDOW)
    time.sleep(3.0)
    target = next((w for w in windows(app) if "dv-edit-host" in str(w.get("title") or "")), None)
    if not target:
        print("[A] Win32 EDIT 靶子没起来")
        edit_proc.kill()
        return 1
    print(f"[A] 靶子 {target['id']} is_focused={target.get('is_focused')}")
    ra = app.call("type", text="hello", window_id=target["id"])
    code_a = (ra.get("error") or {}).get("code")
    refs = (app.call("snapshot", window_id=target["id"]).get("observed") or {}).get("refs") or []
    tf = next((r for r in refs if r.get("role") in ("textfield", "edit", "document")), None)
    val = None
    if tf:
        val = ((app.call("get", ref=tf["ref"], property="value").get("observed") or {}).get("data") or {}).get("value")
    print(f"[A] type 无 ref: ok={ra.get('ok')} provider={ra.get('provider')} code={code_a} 读回={val!r}")
    edit_proc.kill()
    ok_a = bool(ra.get("ok")) and ra.get("provider") == "cua" and val == "hello"

    # ---------- B. WPF/XAML：必须回 needs_foreground，不许误报 stale_ref ----------
    cleanup()
    time.sleep(0.5)
    subprocess.Popen(["powershell", "-NoProfile", "-STA", "-File", str(WPF_TARGET)],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    time.sleep(4.0)
    target = next((w for w in windows(app) if "dv-state-fixture" in str(w.get("title") or "")), None)
    if not target:
        print("[B] WPF 靶子没起来")
        cleanup()
        return 1
    rb = app.call("type", text="XYZ", window_id=target["id"])
    code_b = (rb.get("error") or {}).get("code")
    print(f"[B] type 无 ref: ok={rb.get('ok')} provider={rb.get('provider')} code={code_b}")
    print(f"[B] message: {str((rb.get('error') or {}).get('message'))[:160]}")
    ok_b = rb.get("provider") == "cua" and code_b == "needs_foreground"
    cleanup()

    ok = ok_a and ok_b
    print("结论:", "通过（EDIT 成功 / XAML 如实回 needs_foreground）" if ok else "未通过")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
