"""主人控制台 UI（仅本机 127.0.0.1 / ::1 可达，对 key 库只读，写操作一律经 broker）。

K5 + S8 鉴权选型说明：
1. 程序化访问：保留「127.0.0.1 本机来源 + X-API-Key 鉴权且 caller 必须在 managers 名册内」。
2. 浏览器访问（S8，主人 2026-11-27 拍板）：浏览器不自带 X-API-Key，改为控制台登录框，
   输入 主人 经 `dv-keys.py console-password` 设置的密码换取短时会话 cookie。
   - 密码加盐 scrypt 哈希存于受保护的 api-keys.json 顶层 `console_password` 字段（明文不落盘、不进日志）。
   - 会话 TTL 定为 3600 秒（1 小时，远小于 1 天），仅存内存，重启或过期即失效。
   - 未登录且无有效管理 key 时，`/console` 只返回登录框（不含任何 key / 名册 / 审计数据），`/console/state` 直接拒绝。
"""
from __future__ import annotations

import hashlib
import html
import json
import math
import secrets
import threading
import time
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

from . import auth as dvauth
from . import gateway_keys as dvgw

SESSION_COOKIE_NAME = "dv_console_session"
SESSION_HEADER_NAME = "X-Console-Session"
# S8：短时会话有效期 1 小时（3600 秒，< 1 天）
SESSION_TTL_S = 3600.0
ALLOWED_CONSOLE_HOSTS: frozenset[str] = frozenset({"127.0.0.1:56202", "localhost:56202"})


def _hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_allowed_console_host(host_header: str | None) -> bool:
    """C7：只接受 Host 为 127.0.0.1:56202 或 localhost:56202（防 DNS 重绑定）。"""
    h = (host_header or "").strip().lower()
    return h in ALLOWED_CONSOLE_HOSTS


class ConsoleSessionStore:
    """仅存内存的主人控制台短时会话表（C6 只存令牌哈希；C5 绑定密码 salt）。"""

    def __init__(self, ttl_s: float = SESSION_TTL_S) -> None:
        self.ttl_s = float(ttl_s)
        self._lock = threading.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}

    def create(self, *, salt: str | None = None) -> tuple[str, str]:
        token = secrets.token_urlsafe(32)
        token_hash = _hash_session_token(token)
        now_mono = time.monotonic()
        exp_epoch = time.time() + self.ttl_s
        expires_at = datetime.fromtimestamp(exp_epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._lock:
            self._gc_locked(now_mono)
            self._sessions[token_hash] = {
                "exp": now_mono + self.ttl_s,
                "expires_at": expires_at,
                "salt": salt,
            }
        return token, expires_at

    def verify(self, token: str | None, *, current_salt: str | None = None) -> bool:
        if not token:
            return False
        token_hash = _hash_session_token(token)
        now_mono = time.monotonic()
        with self._lock:
            rec = self._sessions.get(token_hash)
            if rec is None:
                return False
            if now_mono >= float(rec.get("exp", 0.0)):
                self._sessions.pop(token_hash, None)
                return False
            if current_salt is not None and rec.get("salt") != current_salt:
                self._sessions.pop(token_hash, None)
                return False
            return True

    def revoke(self, token: str | None) -> None:
        if not token:
            return
        token_hash = _hash_session_token(token)
        with self._lock:
            self._sessions.pop(token_hash, None)

    def _gc_locked(self, now: float) -> None:
        expired = [k for k, rec in self._sessions.items() if now >= float(rec.get("exp", 0.0))]
        for k in expired:
            self._sessions.pop(k, None)


class ConsoleLoginThrottle:
    """C4 登录节流（全局计数：5 次失败锁 5 分钟，翻倍封顶 60 分钟；锁定期不跑 scrypt、不计次）。"""

    FAIL_THRESHOLD = 5
    BASE_LOCK_S = 300.0
    MAX_LOCK_S = 3600.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fail_count = 0
        self._total_failures = 0
        self._lock_level = 0
        self._locked_until = 0.0

    def check_locked(self) -> int | None:
        now = time.monotonic()
        with self._lock:
            if now < self._locked_until:
                return max(1, math.ceil(self._locked_until - now))
            return None

    def record_failure(self) -> tuple[bool, int | None, int]:
        now = time.monotonic()
        with self._lock:
            if now < self._locked_until:
                return False, max(1, math.ceil(self._locked_until - now)), self._total_failures
            self._fail_count += 1
            self._total_failures += 1
            if self._fail_count >= self.FAIL_THRESHOLD:
                self._lock_level += 1
                lock_s = min(self.MAX_LOCK_S, self.BASE_LOCK_S * (2 ** (self._lock_level - 1)))
                self._locked_until = now + lock_s
                self._fail_count = 0
                return True, int(lock_s), self._total_failures
            return False, None, self._total_failures

    def record_success(self) -> None:
        with self._lock:
            self._fail_count = 0
            self._total_failures = 0
            self._lock_level = 0
            self._locked_until = 0.0


def extract_session_cookie(cookie_header: str | None) -> str | None:
    if not cookie_header:
        return None
    jar = SimpleCookie()
    try:
        jar.load(cookie_header)
    except Exception:  # noqa: BLE001
        return None
    morsel = jar.get(SESSION_COOKIE_NAME)
    return morsel.value if morsel else None


def render_login_html(error_msg: str = "") -> str:
    err_html = f'<p class="err">{html.escape(error_msg)}</p>' if error_msg else ""
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>desktop-verbs 主人控制台登录</title>
<style>
body {{ font-family: system-ui, sans-serif; margin: 48px auto; max-width: 420px; background: #f7f8fa; color: #1f2328; }}
.card {{ background: #fff; border: 1px solid #d0d7de; border-radius: 8px; padding: 24px; }}
input[type=password] {{ width: 100%; box-sizing: border-box; padding: 8px 10px; margin: 10px 0 14px; border: 1px solid #d0d7de; border-radius: 6px; }}
button {{ padding: 8px 16px; border: 0; border-radius: 6px; background: #0969da; color: #fff; cursor: pointer; }}
.err {{ color: #cf222e; font-size: 14px; }}
</style>
</head>
<body>
<div class="card">
  <h2>主人控制台登录</h2>
  <p>请输入通过 <code>dv-keys.py console-password</code> 设置的控制台密码：</p>
  {err_html}
  <form method="post" action="/console/login">
    <input type="password" name="password" placeholder="控制台密码" required autofocus />
    <button type="submit">登录</button>
  </form>
</div>
</body>
</html>
"""


def is_local_client(client_address: tuple[str, int] | Any) -> bool:
    host = str(client_address[0]) if client_address else ""
    return host in ("127.0.0.1", "::1", "::ffff:127.0.0.1")


def _tail_jsonl(path: Path, limit: int = 30) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for raw in lines[-limit:]:
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                out.append(obj)
        except json.JSONDecodeError:
            continue
    out.reverse()
    return out


def console_state(
    *,
    store: dvauth.KeyStore,
    gateway_audit_path: Path,
    broker_audit_path: Path,
    elevation_health: dict[str, Any],
) -> dict[str, Any]:
    store.maybe_reload()
    mgrs = set(store.managers())
    keys = [
        {**k, "is_manager": str(k.get("caller") or "") in mgrs}
        for k in store.agents()
    ]
    return {
        "ok": True,
        "auth": store.stats(),
        "managers": store.managers(),
        "keys": keys,
        "broker": elevation_health,
        "gateway_audit": _tail_jsonl(gateway_audit_path, 30),
        "broker_audit": _tail_jsonl(broker_audit_path, 30),
    }


def render_console_html(state: dict[str, Any]) -> str:
    managers = ", ".join(html.escape(str(m)) for m in state.get("managers") or []) or "(空)"
    broker_ok = bool((state.get("broker") or {}).get("ok"))
    rows = []
    for k in state.get("keys") or []:
        rows.append(
            "<tr>"
            f"<td><code>{html.escape(str(k.get('id', '')))}</code></td>"
            f"<td>{html.escape(str(k.get('caller', '')))}</td>"
            f"<td>{html.escape(', '.join(k.get('scopes') or []))}</td>"
            f"<td>{'是' if k.get('full_access') else '否'}</td>"
            f"<td>{html.escape(str(k.get('derived_status', '')))}</td>"
            f"<td>{html.escape(str(k.get('created', '')))}</td>"
            f"<td>{html.escape(str(k.get('note', '')))}</td>"
            "</tr>"
        )
    keys_html = "\n".join(rows) or "<tr><td colspan='7'>暂无记录</td></tr>"
    audit_rows = []
    for a in (state.get("gateway_audit") or [])[:15]:
        audit_rows.append(
            "<tr>"
            f"<td>{html.escape(str(a.get('ts', '')))}</td>"
            f"<td><code>{html.escape(str(a.get('request_id', '')))}</code></td>"
            f"<td>{html.escape(str(a.get('caller', '')))}</td>"
            f"<td>{html.escape(str(a.get('verb', '')))}</td>"
            f"<td>{html.escape(str(a.get('target_caller', '')))}</td>"
            f"<td>{html.escape(str(a.get('status', '')))}</td>"
            "</tr>"
        )
    audit_html = "\n".join(audit_rows) or "<tr><td colspan='6'>暂无流水</td></tr>"
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>desktop-verbs 主人控制台（仅本机）</title>
<style>
body {{ font-family: system-ui, sans-serif; margin: 24px; background: #f7f8fa; color: #1f2328; }}
h1, h2 {{ margin: 16px 0 8px; }}
.card {{ background: #fff; border: 1px solid #d0d7de; border-radius: 8px; padding: 16px; margin-bottom: 16px; }}
table {{ border-collapse: collapse; width: 100%; font-size: 14px; }}
th, td {{ border: 1px solid #d8dee4; padding: 6px 10px; text-align: left; }}
th {{ background: #f6f8fa; }}
code {{ background: #eff1f3; padding: 2px 5px; border-radius: 4px; }}
</style>
</head>
<body>
<h1>desktop-verbs 主人控制台</h1>
<div class="card">
  <div><strong>Broker 通道：</strong>{'可用' if broker_ok else '不可用'}</div>
  <div><strong>管理名册 (managers)：</strong>{managers}</div>
  <div><strong>Key 库路径：</strong><code>{html.escape(str((state.get('auth') or {}).get('path', '')))}</code>（只读展示，写操作一律走 broker + 安全桌面确认）</div>
</div>
<div class="card">
  <h2>API Keys（脱敏）</h2>
  <table>
    <thead><tr><th>key_id</th><th>caller</th><th>scopes</th><th>full_access</th><th>状态</th><th>创建时间</th><th>备注</th></tr></thead>
    <tbody>{keys_html}</tbody>
  </table>
</div>
<div class="card">
  <h2>最近网关审计流水</h2>
  <table>
    <thead><tr><th>时间</th><th>request_id</th><th>caller</th><th>操作</th><th>target_caller</th><th>结果</th></tr></thead>
    <tbody>{audit_html}</tbody>
  </table>
</div>
</body>
</html>
"""
