#!/usr/bin/env python3
"""探针：在**无控制台**的父进程里跑一个动词，看 provider 有没有弹出控制台窗口。

为什么需要它（回归用）：
  ad/cua 都是控制台子系统 exe。父进程**没有控制台**时（守护进程 / MCP 聚合器 /
  计划任务），Windows 会给子进程新分配一个控制台 —— Win11 由 WindowsTerminal 承接，
  于是每次调用都弹一个窗口并抢焦点。这种窗口：
    - 类名为空串（不是 ConsoleWindowClass / CASCADIA_HOSTING_WINDOW_CLASS）
    - 标题先是 "Terminal"，随后变成 exe 全路径
    - WindowsTerminal 冷启 >1s，所以动作本身 0.5s 就结束时，采不到就等于漏掉
  所以判据必须是「pythonw 起的无控制台进程 + 50ms 密集采样 + 枚举全部顶层窗口」。

用法::

    python tools/probe_console_window.py list_windows
    python tools/probe_console_window.py find app=explorer.exe name=刷新

通过 = 新增可见窗口 0 个且前台不变；出现标题含 provider exe 名的窗口 = 回归。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / ".state" / "probe_console_window.json"

u = ctypes.windll.user32
WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

INNER = (
    "import json,sys,pathlib\n"
    f"sys.path.insert(0,{str(ROOT)!r})\n"
    "from dv.app import App\n"
    "verb=sys.argv[1]\n"
    "kv={}\n"
    "for p in sys.argv[2:]:\n"
    "    k,v=p.split('=',1)\n"
    "    kv[k]=int(v) if v.isdigit() else (v.lower()=='true' if v.lower() in ('true','false') else v)\n"
    f"app=App.from_config(pathlib.Path({str(ROOT / 'config.json')!r}))\n"
    "out=app.call(verb,**kv)\n"
    f"pathlib.Path({str(OUT)!r}).write_text(json.dumps(out,ensure_ascii=False)[:2000],encoding='utf-8')\n"
)


def _pythonw() -> str:
    cand = Path(sys.executable).with_name("pythonw.exe")
    return str(cand if cand.exists() else sys.executable)


def windows() -> dict[int, tuple[str, str, bool]]:
    out: dict[int, tuple[str, str, bool]] = {}

    def cb(h, _):
        n = u.GetWindowTextLengthW(h)
        b = ctypes.create_unicode_buffer(n + 1)
        u.GetWindowTextW(h, b, n + 1)
        c = ctypes.create_unicode_buffer(256)
        u.GetClassNameW(c, 256)
        out[int(h)] = (c.value, b.value, bool(u.IsWindowVisible(h)))
        return True

    u.EnumWindows(WNDENUMPROC(cb), 0)
    return out


def foreground() -> str:
    h = u.GetForegroundWindow()
    n = u.GetWindowTextLengthW(h)
    b = ctypes.create_unicode_buffer(n + 1)
    u.GetWindowTextW(h, b, n + 1)
    return b.value


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 1
    OUT.parent.mkdir(exist_ok=True)
    OUT.unlink(missing_ok=True)

    base = windows()
    fg_before = foreground()
    proc = subprocess.Popen([_pythonw(), "-c", INNER, *argv], cwd=str(ROOT), stdin=subprocess.DEVNULL)

    seen: dict[int, tuple[str, str, bool]] = {}
    fg_seen: set[str] = {fg_before}
    exited_at = None
    deadline = time.time() + 20
    while time.time() < deadline:
        for h, v in windows().items():
            if h not in base and v[2]:
                seen.setdefault(h, v)
        fg_seen.add(foreground())
        if proc.poll() is not None and exited_at is None:
            exited_at = time.time()
        if exited_at and time.time() - exited_at > 2.5:  # 等 WindowsTerminal 冷启完
            break
        time.sleep(0.05)
    rc = proc.wait()

    result = None
    if OUT.exists():
        try:
            result = json.loads(OUT.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            result = {"_raw": OUT.read_text(encoding="utf-8", errors="replace")[:200]}

    print(f"rc={rc} 新增可见窗口={len(seen)} 前台变化={'是' if fg_seen - {fg_before} else '否'}")
    for h, v in seen.items():
        print(f"  hwnd={h} class={v[0]!r} title={v[1]!r}")
    if fg_seen - {fg_before}:
        print(f"  抢到过焦点: {sorted(fg_seen - {fg_before})}")
    print("回执:", json.dumps(result, ensure_ascii=False)[:300] if result else "（无）")
    ok = not seen and not (fg_seen - {fg_before})
    print("结论:", "通过（无窗口、没抢焦点）" if ok else "失败（有窗口或抢了焦点）")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
