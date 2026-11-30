#!/usr/bin/env python3
r"""管理我们自己的 cua-driver daemon（隔离命名管道，不碰系统里那个 0.6.8）。

用法::

    python tools/cua_daemon.py start     # 起在 \\.\pipe\dv-cua
    python tools/cua_daemon.py status    # 活着吗 + 版本
    python tools/cua_daemon.py stop

为什么单开一个：系统里跑的是 0.6.8（计划任务 cua-driver-serve），工具面是旧版。
我们的适配层要 0.46.1，但不能去动系统那个进程。命名管道是天然隔离的。

注意：socket 字符串必须用 2 个反斜杠开头（Windows 标准形式 ``\\.\pipe\<name>``）。
从 bash/MSYS 传参数时反斜杠会被吞，所以这里用 Python 直接传 argv，不经 shell。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / ".state"
PID_FILE = STATE / "cua.pid"
EXE = ROOT / "vendor" / "bin" / "cua" / "cua-driver.exe"
DEFAULT_SOCKET = "\\\\.\\pipe\\dv-cua"  # 源码里写 4 个，py 源码转义后 = 2 个反斜杠


def read_config_socket() -> str:
    cfg = ROOT / "config.json"
    if not cfg.exists():
        return DEFAULT_SOCKET
    data = json.loads(cfg.read_text(encoding="utf-8"))
    return data.get("providers", {}).get("cua", {}).get("socket") or DEFAULT_SOCKET


def read_config_flags() -> tuple[str, bool, list[str]]:
    """(permission_mode, dangerously_bypass_approvals, grants) —— 都在 config.json 的 providers.cua 里。"""
    cfg = ROOT / "config.json"
    if not cfg.exists():
        return "standard", False, []
    data = json.loads(cfg.read_text(encoding="utf-8"))
    cua = data.get("providers", {}).get("cua", {}) or {}
    mode = str(cua.get("permission_mode") or "standard")
    bypass = bool(cua.get("dangerously_bypass_approvals") or False)
    grants = [str(g) for g in (cua.get("grants") or [])]
    return mode, bypass, grants


def alive(pid: int) -> bool:
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command", f"(Get-Process -Id {pid} -ErrorAction SilentlyContinue).Id"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    return out == str(pid)


def status() -> int:
    socket = read_config_socket()
    print(f"socket = {socket!r}")
    if PID_FILE.exists():
        pid = int(PID_FILE.read_text().strip() or 0)
        print(f"pid    = {pid} ({'alive' if pid and alive(pid) else 'dead'})")
    else:
        print("pid    = (no pid file)")
    try:
        probe = subprocess.run(
            [str(EXE), "call", "health_report", "--socket", socket],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        print("health = timeout")
        return 1
    if probe.returncode != 0:
        print("health = unreachable")
        print((probe.stdout or probe.stderr).strip()[:200])
        return 1
    payload = json.loads(probe.stdout)
    build = payload.get("build", {})
    print(f"health = ok, version {build.get('version')} ({build.get('git_sha', '')[:8]})")
    return 0


def start() -> int:
    if status() == 0:
        print("已在运行，不重复启动")
        return 0
    socket = read_config_socket()
    STATE.mkdir(exist_ok=True)
    argv = [
        str(EXE),
        "serve",
        "--socket",
        socket,
        "--pid-file",
        str(PID_FILE),
        "--no-overlay",
    ]
    mode, bypass, grants = read_config_flags()
    argv += ["--permission-mode", mode]
    if mode == "standard":
        # --grant 只在 standard 下有效
        for g in grants:
            argv += ["--grant", g]
    if bypass:
        argv += ["--dangerously-bypass-approvals"]
    print(f"权限模式 = {mode}", "（已放行 approvals）" if bypass else "")
    print("启动:", " ".join(argv[:3]), "…")
    proc = subprocess.Popen(
        argv,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    print(f"已拉起 pid={proc.pid}")
    import time

    for _ in range(20):
        time.sleep(0.5)
        if status() == 0:
            return 0
    print("启动后 10 秒内没连上")
    return 1


def stop() -> int:
    if not PID_FILE.exists():
        print("没有 pid 文件")
        return 0
    pid = int(PID_FILE.read_text().strip() or 0)
    if pid and alive(pid):
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
        print(f"已结束 pid={pid}")
    PID_FILE.unlink(missing_ok=True)
    return 0


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "status"
    return {"start": start, "stop": stop, "status": status}.get(cmd, status)()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
