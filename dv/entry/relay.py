"""字节中继：把入口服务从「交互式桌面会话」搬到任意会话。

为什么需要它（和 desktop_mcp_bridge 同一个理由，但这层不绑上游）：
  Windows 的 sshd 登录落在 session 0，UIA 看不到 session 1（正在用的桌面）。
  在 SSH 里直接跑 agent-desktop 拿到的是空列表 —— 实测如此。
  所以入口服务必须在 **session 1** 里跑，调用方（session 0）通过 loopback TCP 接进来。

两种模式：

  --listen    在 session 1 常驻，监听 127.0.0.1:56201。每来一个连接：先读一行
              ``DV-RELAY 1 caller=<id>`` 前言（定 ref 作用域），再起一个
              ``python -m dv.entry.mcp`` 子进程，双向搬字节（不解析 MCP）
  --connect   在 session 0 的调用方里跑：发前言，然后把 stdin/stdout 和 socket 对搬。
              调用方（聚合器）把它当普通 stdio MCP server 用

前言不过子进程，所以不会污染 MCP 帧。
"""
from __future__ import annotations

import os
import json
import re
import socket
import subprocess
import sys
import threading
from pathlib import Path

HOST = "127.0.0.1"
PORT = int(os.environ.get("DV_RELAY_PORT", "56201"))
ROOT = Path(__file__).resolve().parent.parent.parent
if __package__ in {None, ''}:
    sys.path = [p for p in sys.path if Path(p or '.').resolve() != Path(__file__).resolve().parent]
    sys.path.insert(0,str(ROOT))
LOG = ROOT / ".state" / "relay.log"
MAGIC = "DV-RELAY 1"
GATEWAY = os.environ.get('DV_GATEWAY_URL','http://127.0.0.1:56202')


def log(msg: str) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(msg + "\n")
    except OSError:
        pass


def _sid(raw: str, limit: int = 30) -> str:
    clean = re.sub(r"[^A-Za-z0-9_-]", "_", str(raw)).strip("_")
    return (clean or "relay")[:limit]


def _child_env(caller: str) -> dict[str, str]:
    env = dict(os.environ)
    env["DV_CALLER"] = _sid(caller)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(ROOT)
    return env


def _spawn(caller: str, key: str) -> subprocess.Popen:
    env = _child_env(caller)
    env['DV_RELAY_AUTH'] = '1'
    child = subprocess.Popen(
        [sys.executable, "-m", "dv.entry.mcp"],
        cwd=str(ROOT),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    )
    assert child.stdin is not None
    child.stdin.write((json.dumps({'url':GATEWAY,'key':key})+'\n').encode())
    child.stdin.flush()
    return child


def _sock_to_fd(sock: socket.socket, writer, name: str) -> None:
    try:
        while True:
            data = sock.recv(65536)
            if not data:
                break
            writer.write(data)
            writer.flush()
    except Exception as exc:  # noqa: BLE001
        log(f"[{name}] sock->child stop: {type(exc).__name__}: {exc}")


def _fd_to_sock(reader, sock: socket.socket, name: str) -> None:
    try:
        while True:
            data = reader.read1(65536) if hasattr(reader, "read1") else os.read(reader.fileno(), 65536)
            if not data:
                break
            sock.sendall(data)
    except Exception as exc:  # noqa: BLE001
        log(f"[{name}] child->sock stop: {type(exc).__name__}: {exc}")
    finally:
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _read_preamble(conn: socket.socket) -> str:
    """读 ``DV-RELAY 1 caller=<id>\\n``；读不到就按默认 caller 处理（老客户端兼容）。"""
    buf = b""
    conn.settimeout(5)
    try:
        while b"\n" not in buf and len(buf) < 4096:
            chunk = conn.recv(1)
            if not chunk:
                break
            buf += chunk
    except OSError:
        pass
    finally:
        conn.settimeout(None)
    line = buf.decode("utf-8", "replace").strip()
    if not line.startswith(MAGIC):
        raise ValueError('authenticated relay preamble required')
    m = re.search(r"key=([^\s]+)", line)
    if not m:
        raise ValueError('API key required')
    return m.group(1)


def serve_one(conn: socket.socket, addr) -> None:
    try:
        key = _read_preamble(conn)
        from dv.entry.remote import RemoteApp
        identity = RemoteApp(GATEWAY, key).request('/identity')
        if not identity.get('ok'):
            raise ValueError('relay authentication rejected')
        caller = identity['caller']
    except Exception:
        conn.close()
        log('relay authentication rejected')
        return
    log(f"accept {addr} caller={caller}")
    child = _spawn(caller, key)
    t1 = threading.Thread(target=_sock_to_fd, args=(conn, child.stdin, "sock->child"), daemon=True)
    t2 = threading.Thread(target=_fd_to_sock, args=(child.stdout, conn, "child->sock"), daemon=True)
    t1.start()
    t2.start()
    t1.join()
    t2.join(timeout=3)
    for closer in (child.terminate, conn.close):
        try:
            closer()
        except Exception:  # noqa: BLE001
            pass
    log(f"closed {addr} caller={caller}")


def listen() -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        srv.bind((HOST, PORT))
    except OSError as exc:
        log(f"bind {HOST}:{PORT} 失败（{exc}）—— 已经有实例在跑，退出")
        raise SystemExit(0)
    srv.listen(8)
    log(f"listening {HOST}:{PORT} root={ROOT} py={sys.executable}")
    while True:
        conn, addr = srv.accept()
        threading.Thread(target=serve_one, args=(conn, addr), daemon=True).start()


def connect(caller: str) -> None:
    import json
    from dv.client import load_config
    cfg = load_config(os.environ.get('DV_AGENT_CONFIG'))
    sock = socket.create_connection((HOST, PORT), timeout=None)
    sock.sendall(f"{MAGIC} key={cfg['api_key']}\n".encode("utf-8"))
    t1 = threading.Thread(target=_fd_to_sock, args=(sys.stdin.buffer, sock, "stdin->sock"), daemon=True)
    t2 = threading.Thread(target=_sock_to_fd, args=(sock, sys.stdout.buffer, "sock->stdout"), daemon=True)
    t1.start()
    t2.start()
    t2.join()
    os._exit(0)


def main(argv: list[str]) -> int:
    if "--listen" in argv:
        listen()
        return 0
    caller = os.environ.get("DV_CALLER") or f"relay-{os.getpid()}"
    if "--connect" in argv:
        connect(caller)
        return 0
    print(__doc__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
