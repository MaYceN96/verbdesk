#!/usr/bin/env python3
"""通用客户端：curl 的替代品，处理重试、超时、错误码映射。

用法：
    python bin/dv-client.py click --ref btn_submit
    python bin/dv-client.py snapshot --pid 1234
    GATEWAY_URL=http://host:56202 python bin/dv-client.py verbs

环境变量：
    GATEWAY_URL  默认 http://127.0.0.1:56202
    CALLER       默认 dv-client
    TIMEOUT      默认 180（秒）
    MAX_RETRIES  默认 1
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

DEFAULT_URL = os.environ.get("GATEWAY_URL", "http://127.0.0.1:56202")
DEFAULT_CALLER = os.environ.get("CALLER", "dv-client")
DEFAULT_TIMEOUT = int(os.environ.get("TIMEOUT", "180"))
DEFAULT_MAX_RETRIES = int(os.environ.get("MAX_RETRIES", "1"))

# 客户端可重试的码（同 retry 中间件的逻辑）
_RETRYABLE_CODES = frozenset({"stale_ref", "needs_foreground", "provider_unavailable"})


def _base(url: str) -> str:
    return url.rstrip("/")


def _req(
    path: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    url = f"{_base(DEFAULT_URL)}{path}"
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    data = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8") if body else None
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        payload = exc.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(payload) if payload else {}
        except Exception:
            detail = {"raw": payload[:500]}
        detail["_http_status"] = exc.code
        return detail
    except urllib.error.URLError as exc:
        return {"ok": False, "error": f"连接失败: {exc.reason}", "_http_status": 0}


def _call(
    verb: str,
    args: dict,
    *,
    caller: str = DEFAULT_CALLER,
    idempotency_key: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    max_retries: int = DEFAULT_MAX_RETRIES,
) -> dict:
    """执行一次动词，自动重试可重试错误码。"""
    headers: dict[str, str] = {"X-Caller": caller}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key

    last: dict = {}
    for attempt in range(1 + max_retries):
        body = {"verb": verb, "args": args}
        last = _req("/call", method="POST", body=body, headers=headers, timeout=timeout)
        if last.get("ok") or not last.get("error"):
            return last
        code = (last.get("error") or {}).get("code") if isinstance(last.get("error"), dict) else None
        code = code or str(last.get("error", "")).split(":")[0].strip()
        if attempt < max_retries and code in _RETRYABLE_CODES:
            time.sleep(0.3 * (attempt + 1))
            continue
        break
    return last


# ── 子命令 ──────────────────────────────────────────────────────────────

def cmd_call(args: argparse.Namespace) -> None:
    body_args = {}
    # 把 known verb 之外的 kv 全塞进 args
    for kv in args.kv:
        if "=" not in kv:
            print(f"error: {kv!r} 不是 key=value 格式", file=sys.stderr)
            raise SystemExit(1)
        k, v = kv.split("=", 1)
        # 数字/布尔自动转
        if v.lower() == "true":
            v = True
        elif v.lower() == "false":
            v = False
        else:
            try:
                v = int(v)
            except ValueError:
                try:
                    v = float(v)
                except ValueError:
                    pass
        body_args[k] = v
    result = _call(
        args.verb,
        body_args,
        caller=args.caller,
        idempotency_key=args.idempotency_key,
        timeout=args.timeout,
        max_retries=args.retries,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


def cmd_verbs(args: argparse.Namespace) -> None:
    r = _req("/verbs")
    print(json.dumps(r, ensure_ascii=False, indent=2))


def cmd_health(args: argparse.Namespace) -> None:
    r = _req("/health")
    print(json.dumps(r, ensure_ascii=False, indent=2))


def cmd_shell(args: argparse.Namespace) -> None:
    """交互式：读一行 verb+args，写回执。用于管道。"""
    print(f"desktop-verbs shell (gateway={DEFAULT_URL}, caller={args.caller})", file=sys.stderr)
    print("输入格式: verb [key=value ...]（空行退出）", file=sys.stderr)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            break
        parts = line.split()
        verb = parts[0]
        body_args: dict = {}
        for kv in parts[1:]:
            if "=" not in kv:
                print(f"skip: {kv!r}", file=sys.stderr)
                continue
            k, v = kv.split("=", 1)
            body_args[k] = v
        result = _call(verb, body_args, caller=args.caller)
        print(json.dumps(result, ensure_ascii=False))


# ── CLI ─────────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="desktop-verbs 通用客户端",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
示例:
  %(prog)s click --ref btn_submit
  %(prog)s snapshot --pid 1234
  %(prog)s --url http://host:56202 list_windows
  GATEWAY_URL=http://host:56202 %(prog)s verbs
""",
    )
    ap.add_argument("--url", default=DEFAULT_URL, help=f"Gateway 地址（默认 {DEFAULT_URL}）")
    ap.add_argument("--caller", default=DEFAULT_CALLER, help="调用者标识（X-Caller header）")
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="请求超时秒数")
    ap.add_argument("--retries", type=int, default=DEFAULT_MAX_RETRIES, help="最大重试次数")
    ap.add_argument("--idempotency-key", "-i", help="幂等键（防止网络抖动导致重复执行）")
    sub = ap.add_subparsers(dest="command")

    p_call = sub.add_parser("call", help="执行动词")
    p_call.add_argument("verb")
    p_call.add_argument("kv", nargs="*", help="args: key=value ...")
    p_call.set_defaults(func=cmd_call)

    p_verbs = sub.add_parser("verbs", help="动词目录")
    p_verbs.set_defaults(func=cmd_verbs)

    p_health = sub.add_parser("health", help="健康检查")
    p_health.set_defaults(func=cmd_health)

    p_shell = sub.add_parser("shell", help="交互式 REPL（管道友好）")
    p_shell.set_defaults(func=cmd_shell)

    args = ap.parse_args(argv)
    if not args.command:
        ap.print_help()
        return 0
    args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
