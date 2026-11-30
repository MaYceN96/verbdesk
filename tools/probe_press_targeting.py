"""探针：`press` 带 window_id 到底把键送到哪。

做法（不碰真键盘、不往自己的终端打字）：
  1. 起**两个**原生 Win32 EDIT 靶子 A / B（只有原生 EDIT 能在后台收 WM_CHAR）
  2. 把 A 抬到前台
  3. 用 cua 的 press，但 `window_id` 指向**后台的 B**
  4. 分别读 A / B 的内容 —— 键落在谁那儿，就是「定向」到底真不真

判据：
  - B 收到 "z"、A 没收到  → 定向是真的（pid 级投递）
  - A 收到、B 没收到      → 全局输入（`route: global_input`），所谓定向是假的
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dv.app import App  # noqa: E402

EDIT_PYW = ROOT / "fixtures" / "win32_edit_target.pyw"
TITLE = "dv-edit-host"


def _spawn_edit() -> tuple[subprocess.Popen, int, int]:
    exe = Path(sys.executable).with_name("pythonw.exe")
    if not exe.exists():
        exe = Path(sys.executable)
    launcher = subprocess.Popen(
        [str(exe), str(EDIT_PYW)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    _launchers.append(launcher)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        hwnd = _top_window_for_pid(launcher.pid)
        if hwnd is not None:
            owner = ctypes.c_ulong()
            ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            return launcher, hwnd, int(owner.value)
        hwnd = _top_window_by_title(TITLE, set(_claimed_windows))
        if hwnd is not None:
            _claimed_windows.append(hwnd)
            owner = ctypes.c_ulong()
            ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            return launcher, hwnd, int(owner.value)
        time.sleep(0.05)
    raise RuntimeError(f"靶窗启动器 {launcher.pid} 未创建顶层 HWND")


def _top_window_for_pid(pid: int) -> int | None:
    user32 = ctypes.windll.user32
    hwnds: list[int] = []
    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    get_pid = user32.GetWindowThreadProcessId
    get_pid.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    get_pid.restype = ctypes.c_ulong

    @enum_proc
    def visit(hwnd, _):
        owner = ctypes.c_ulong()
        get_pid(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            hwnds.append(int(hwnd))
        return True

    user32.EnumWindows(visit, 0)
    return hwnds[0] if hwnds else None


def _top_window_by_title(title: str, excluded: set[int] | None = None) -> int | None:
    user32 = ctypes.windll.user32
    hwnds: list[int] = []
    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    @enum_proc
    def visit(hwnd, _):
        text = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, text, len(text))
        if text.value == title and int(hwnd) not in (excluded or set()) and user32.IsWindowVisible(hwnd):
            hwnds.append(int(hwnd))
        return True

    user32.EnumWindows(visit, 0)
    return hwnds[0] if hwnds else None


def _wins(app: App) -> list[dict]:
    result = app.providers["cua"].call("list_windows", {})
    data = result.data if isinstance(result.data, dict) else {}
    rows = data.get("_legacy_windows") or data.get("windows") or []
    return [
        {"id": f"w-{row.get('window_id')}", "pid": row.get("pid"), "title": row.get("title", "")}
        for row in rows
        if isinstance(row, dict) and row.get("window_id") is not None
    ]


def _text_of(app: App, window: dict) -> str:
    """读 EDIT 内容：snapshot 里 textfield 的 value/text。"""
    snap = app.call("snapshot", provider="cua", pid=window["pid"], window_id=window["id"])
    refs = (snap.get("observed") or {}).get("refs") or []
    for r in refs:
        if str(r.get("role")) == "textfield":
            return str(r.get("value") or r.get("text") or "")
    data = (snap.get("observed") or {}).get("data") or {}
    return str(data.get("text") or "")


MODE = os.environ.get("DV_F08_MODE", "foreground")
_launchers: list[subprocess.Popen] = []
_claimed_windows: list[int] = []


def _native_text(pid: int) -> str:
    user32 = ctypes.windll.user32
    send_timeout = user32.SendMessageTimeoutW
    send_timeout.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t,
                             ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
                             ctypes.POINTER(ctypes.c_size_t)]
    send_timeout.restype = ctypes.c_ssize_t
    hwnds = []
    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    get_pid = user32.GetWindowThreadProcessId
    get_pid.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    get_pid.restype = ctypes.c_ulong

    @enum_proc
    def visit(hwnd, _):
        owner = ctypes.c_ulong()
        get_pid(hwnd, ctypes.byref(owner))
        if owner.value == int(pid) and user32.IsWindowVisible(hwnd):
            hwnds.append(hwnd)
        return True

    user32.EnumWindows(visit, 0)
    for parent in hwnds:
        children = []
        @enum_proc
        def visit_child(hwnd, _):
            cls = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, cls, len(cls))
            if cls.value == "Edit":
                children.append(hwnd)
            return True
        user32.EnumChildWindows(parent, visit_child, 0)
        for hwnd in children:
            buf = ctypes.create_unicode_buffer(4096)
            copied = ctypes.c_size_t()
            result = send_timeout(
                hwnd, 0x000D, len(buf), ctypes.addressof(buf), 0x0002, 1000,
                ctypes.byref(copied),
            )
            if result and buf.value:
                return buf.value
    return ""


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Probe targeted press delivery against owned Win32 fixtures")
    parser.add_argument("--mode", choices=("foreground", "background"), default=MODE)
    opts = parser.parse_args()
    app = App.from_config(str(ROOT / "config.json"))
    children: list[tuple[subprocess.Popen, int, int]] = []
    try:
        for _ in range(2):
            children.append(_spawn_edit())
        time.sleep(3)
        fresh = []
        for child, hwnd, owner_pid in children:
            title = ctypes.create_unicode_buffer(256)
            ctypes.windll.user32.GetWindowTextW(hwnd, title, len(title))
            if TITLE in title.value:
                fresh.append({"id": f"w-{hwnd}", "pid": owner_pid, "root_pid": child.pid, "title": title.value})
        if len(fresh) < 2:
            print(f"FAIL 靶子起不来（拿到 {len(fresh)} 个）")
            return 2
        a_w, b_w = fresh[0], fresh[1]
        print(f"A(前台) = {a_w['id']} pid={a_w['pid']}   B(后台/被定向) = {b_w['id']} pid={b_w['pid']}")

        # Fixture creates fresh empty controls; verify the baseline independently.
        for w in (a_w, b_w):
            baseline = _native_text(int(w["pid"]))
            if baseline:
                raise RuntimeError(f"靶窗初始内容非空，拒绝继续探测: {w['id']}={baseline!r}")

        mode = opts.mode
        print(f"probe mode={mode}")
        if mode == "foreground":
            foc = app.call("focus_window", window_id=a_w["id"])
            print("focus A:", json.dumps(foc, ensure_ascii=False)[:1200])
            time.sleep(0.4)
            if not foc.get("ok"):
                print("VERDICT=needs_foreground")
                return 0
        else:
            print("foreground promotion skipped; A/B remain in their current background state")

        res = app.providers["cua"].call(
            "press", {"combo": "z", "pid": b_w["pid"], "window_id": b_w["id"]}
        )
        data = res.data if isinstance(res.data, dict) else {}
        print("cua press 回执:", json.dumps({
            "ok": res.ok, "route": data.get("route"), "delivery": data.get("delivery"),
            "effect": data.get("effect"), "summary": data.get("summary"),
            "error": res.upstream_error,
        }, ensure_ascii=False)[:1200])
        if not res.ok:
            print("VERDICT=delivery_error")
            return 1

        time.sleep(0.8)
        a_native = _native_text(int(a_w["pid"]))
        b_native = _native_text(int(b_w["pid"]))
        print("native EDIT text:", json.dumps({"A": a_native, "B": b_native}, ensure_ascii=False))
        a_txt, b_txt = _text_of(app, a_w), _text_of(app, b_w)
        print(f"UIA readback：A={a_txt!r} B={b_txt!r}")
        verdict = "unknown"
        if "z" in b_native and "z" not in a_native:
            verdict = "targeted"
        elif "z" in a_native and "z" not in b_native:
            verdict = "global_input"
        print(f"VERDICT={verdict}")
        return 0 if verdict != "unknown" else 1
    finally:
        for w in locals().get("fresh", []):
            try:
                app.call("close_app", window_id=w["id"])
            except Exception as exc:
                print(f"靶窗关闭失败: {exc}", file=sys.stderr)
        known = {child.pid for child, _, _ in children}
        for child in _launchers:
            if child.pid not in known:
                children.append((child, 0, 0))
        for child, hwnd, _owner_pid in children:
            if ctypes.windll.user32.IsWindow(hwnd):
                ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)
            if child.poll() is None:
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    subprocess.run(
                        ["taskkill.exe", "/PID", str(child.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                    )
                    child.wait(timeout=3)


if __name__ == "__main__":
    raise SystemExit(main())
