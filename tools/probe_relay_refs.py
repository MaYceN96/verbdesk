#!/usr/bin/env python3
"""探针：ref 到底在**哪一跳**失效。

链是：云侧 agent → (ssh/stdio) 聚合器 mcp_aggregator.py → (stdio) relay --connect
      → (loopback TCP) relay --listen → (子进程) dv.entry.mcp → AnchorStore

本探针用**同一条连接**连发两次 tools/call（模型=聚合器持有常驻会话时的情形）：
  第 1 次 `snapshot` 拿 ref → 第 2 次 `set_value` 用这个 ref。
若两条通，说明「跨调用失效」不是 dv/中继造成的，而是调用方每次调用都新开了一条连接/进程。

跑法：`python tools/probe_relay_refs.py`
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PY = sys.executable
MARK = f"refprobe{int(time.time()) % 100000}"


class Stdio:
    """极简 JSON-RPC 行协议客户端（中继只搬字节，不解析 MCP）。"""

    def __init__(self, argv: list[str], env: dict | None = None) -> None:
        self.proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=str(ROOT), env=env,
        )
        self.n = 0

    def send(self, method: str, params: dict | None = None) -> int:
        self.n += 1
        req = {"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}}
        self.proc.stdin.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
        self.proc.stdin.flush()
        return self.n

    def wait(self, rid: int, timeout_s: float = 90.0) -> dict:
        deadline = time.time() + timeout_s
        assert self.proc.stdout is not None
        while time.time() < deadline:
            line = self.proc.stdout.readline()
            if not line:
                err = (self.proc.stderr.read() or b"").decode("utf-8", "replace")[:400] if self.proc.stderr else ""
                raise RuntimeError(f"连接断了：{err}")
            try:
                obj = json.loads(line.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                continue
            if obj.get("id") == rid:
                return obj
        raise TimeoutError(f"等 id={rid} 超时")

    def call(self, name: str, args: dict) -> dict:
        rid = self.send("tools/call", {"name": "dv", "arguments": {"verb": name, "args": args}})
        return self.wait(rid)

    def close(self) -> None:
        try:
            self.proc.stdin.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            self.proc.kill()


def _payload(resp: dict) -> dict:
    content = ((resp.get("result") or {}).get("content") or [{}])[0]
    text = content.get("text") or "{}"
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"_raw": text[:400]}


def _relay_up() -> bool:
    import socket

    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", 56201)) == 0


def main() -> int:
    if not _relay_up():
        print("中继没起（127.0.0.1:56201 无监听）——refl 作用域这条只能在中继活着时验")
        return 1

    env = dict(__import__("os").environ)
    env["DV_CALLER"] = "probe-refs"
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONIOENCODING"] = "utf-8"
    cli = Stdio([PY, str(ROOT / "dv" / "entry" / "relay.py"), "--connect"], env=env)

    ok = True
    try:
        cli.send("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                "clientInfo": {"name": "probe-refs", "version": "1"}})
        cli.wait(1)

        # 起一个记事本当靶子（不碰用户正在用的窗口）
        cli.call("launch_app", {"app": "notepad.exe"})
        time.sleep(1.5)
        wins = _payload(cli.call("list_windows", {})).get("observed", {})
        windows = ((wins.get("data") or {}).get("value")) or []
        nb = next((w for w in windows if "notepad" in str(w.get("app_name", "")).lower()), None)
        if not nb:
            print("没拉起记事本，跳过")
            return 1
        wid = nb["id"]

        # 第 1 次调用：snapshot 拿 ref
        snap = _payload(cli.call("snapshot", {"window_id": wid}))
        refs = (snap.get("observed") or {}).get("refs") or []
        WRITABLE = ("edit", "document", "text", "textfield", "textbox", "richtext")
        edit = next((r for r in refs if str(r.get("role") or "").lower() in WRITABLE), None)
        if not edit:
            print(f"快照里没有可写元素（{len(refs)} 个 ref）")
            return 1
        print(f"[1] snapshot → ref={edit['ref']} role={edit.get('role')} name={edit.get('name')!r}")

        # 第 2 次调用：同一个 ref（同一条连接、不同 tools/call）
        res = _payload(cli.call("set_value", {"ref": edit["ref"], "value": MARK}))
        ok1 = bool(res.get("ok"))
        print(f"[2] set_value(ref) → ok={ok1} verified={res.get('verified')} "
              f"code={(res.get('error') or {}).get('code')}")

        # 第 3 次调用：再查一遍，确认字真进去了（find 命中数）
        found = _payload(cli.call("find", {"window_id": wid, "text": MARK}))
        matched = ((found.get("observed") or {}).get("matched")) or 0
        seen = int(matched) > 0
        print(f"[3] 跨调用复查 → 读回标记={seen}")
        ok = ok1 and seen

        print("结论:", "同一条连接上 ref 跨调用可用" if ok else "同一条连接上 ref 也不能跨调用")
    finally:
        cli.close()
        subprocess.run(["taskkill", "/IM", "notepad.exe", "/F"], capture_output=True)
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
