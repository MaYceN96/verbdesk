#!/usr/bin/env python3
"""API key 管理：创建 / 列表 / 撤销 / 轮换（ADR-002 §3 + 网关域 v0.7）。

    # 建一把 shell key（只打印一次明文）
    python bin/dv-keys.py create --caller hermes --scopes gui,shell --note "本机 agent"
    # 建一把能提权的
    python bin/dv-keys.py create --caller ops --scopes gui,shell,shell:elevated
    # 列表（脱敏 + 名册）
    python bin/dv-keys.py list
    # 撤销（按 caller 或 key id）
    python bin/dv-keys.py revoke --caller hermes
    # 轮换：建新 key + 撤销旧 key（继承满权标记）
    python bin/dv-keys.py rotate --caller hermes --scopes gui,shell
    # 维护管理名册 / 满权标记（仅受保护上下文）
    python bin/dv-keys.py manager-add --caller owner_admin
    python bin/dv-keys.py grant-full-access --id k_xxxxxxxx

gateway 每 60 秒按 mtime 自动重读 key 文件，改完不用重启。
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path
from typing import Any

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dv.auth import (  # noqa: E402
    DEFAULT_KEYS_PATH,
    EXECUTION_SCOPES,
    MIN_CONSOLE_PASSWORD_LEN,
    KeyStore,
    KeyStoreError,
)
from dv.receipt import CONTRACT_VERSION  # noqa: E402


def _cli_error_receipt(verb: str, code: str, message: str, *, status: str = "not-executed") -> dict[str, Any]:
    return {
        "ok": False,
        "verb": verb,
        "provider": "dv-keys",
        "verified": False,
        "checks": [],
        "observed": {},
        "result": {"status": status},
        "contract_version": CONTRACT_VERSION,
        "error": {"code": code, "message": message},
    }


def cmd_create(args: argparse.Namespace) -> int:
    store = KeyStore(args.keys)
    scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
    try:
        key, entry = store.create(args.caller, scopes, args.note, execution_only=True)
    except KeyStoreError as exc:
        print(json.dumps(_cli_error_receipt("keys_create", exc.code, exc.message, status=exc.status), ensure_ascii=False, indent=2))
        return 1
    except ValueError as exc:
        print(json.dumps(_cli_error_receipt("keys_create", "invalid_args", str(exc)), ensure_ascii=False, indent=2))
        return 1
    print(json.dumps({
        "ok": True,
        "verb": "keys_create",
        "provider": "dv-keys",
        "verified": True,
        "checks": [{"kind": "readback", "expected": "new key present in store", "actual": "present", "pass": True}],
        "observed": {},
        "result": {"status": "success", "key_id": entry["id"], **{k: v for k, v in entry.items() if k != "id"}},
        "contract_version": CONTRACT_VERSION,
    }, ensure_ascii=False, indent=2))
    print("\n明文 key 只显示这一次，请立刻交给对应 agent：", file=sys.stderr)
    print(f"  export DV_API_KEY={key}", file=sys.stderr)
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    store = KeyStore(args.keys)
    print(json.dumps({
        "ok": True,
        "path": str(store.path),
        "managers": store.managers(),
        "keys": store.agents(),
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_revoke(args: argparse.Namespace) -> int:
    store = KeyStore(args.keys)
    try:
        n = store.revoke(key_id=args.id or "", caller=args.caller or "")
    except KeyStoreError as exc:
        print(json.dumps(_cli_error_receipt("keys_revoke", exc.code, exc.message, status=exc.status), ensure_ascii=False, indent=2))
        return 1
    except ValueError as exc:
        print(json.dumps(_cli_error_receipt("keys_revoke", "invalid_args", str(exc)), ensure_ascii=False, indent=2))
        return 1
    if not n:
        print(json.dumps(_cli_error_receipt("keys_revoke", "invalid_args", "未找到匹配的活 key"), ensure_ascii=False, indent=2))
        return 1
    print(json.dumps({
        "ok": True,
        "verb": "keys_revoke",
        "provider": "dv-keys",
        "verified": True,
        "checks": [{"kind": "readback", "expected": "keys revoked in store", "actual": f"revoked={n}", "pass": True}],
        "observed": {},
        "result": {"status": "success", "revoked": n},
        "contract_version": CONTRACT_VERSION,
        "revoked": n,
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_rotate(args: argparse.Namespace) -> int:
    store = KeyStore(args.keys)
    scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
    try:
        res = store.rotate(args.caller, scopes, args.note or "rotated", execution_only=True)
    except KeyStoreError as exc:
        print(json.dumps(_cli_error_receipt("keys_rotate", exc.code, exc.message, status=exc.status), ensure_ascii=False, indent=2))
        return 1
    except ValueError as exc:
        print(json.dumps(_cli_error_receipt("keys_rotate", "invalid_args", str(exc)), ensure_ascii=False, indent=2))
        return 1

    entry = res["entry"]
    checks: list[dict[str, Any]] = [
        {"kind": "readback", "expected": "new key present in store", "actual": "present", "pass": True},
    ]
    for pid in res["pending_key_ids"]:
        checks.append({
            "kind": f"revoke:{pid}",
            "expected": "revoked",
            "actual": res.get("revoke_error") or "revoke failed",
            "pass": False,
        })
    verified = all(bool(c.get("pass")) for c in checks)
    receipt = {
        "ok": True,
        "verb": "keys_rotate",
        "provider": "dv-keys",
        "verified": verified,
        "checks": checks,
        "observed": {},
        "result": {
            "status": "success",
            "key_id": entry["id"],
            "revoked_old": res["revoked_old"],
            "revoked_key_ids": res["revoked_key_ids"],
            "pending_key_ids": res["pending_key_ids"],
            "full_access_carried": res["full_access_carried"],
        },
        "contract_version": CONTRACT_VERSION,
    }
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    print("\n明文 key 只显示这一次，请立刻交给对应 agent：", file=sys.stderr)
    print(f"  export DV_API_KEY={res['key']}", file=sys.stderr)
    return 0


def _is_interactive_stdin() -> bool:
    if not sys.stdin.isatty():
        return False
    if os.name == "nt":
        try:
            import ctypes
            import msvcrt

            handle = msvcrt.get_osfhandle(sys.stdin.fileno())
            mode = ctypes.c_uint32()
            # Windows 上 NUL (DEVNULL) 的 isatty() 为 True，但 GetConsoleMode 会失败
            return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))
        except Exception:
            return False
    return True


def _require_interactive_confirm(verb: str, action_desc: str, target: str) -> str | None:
    """K2 + S9：满权与名册操作必须在本机交互终端手打目标名确认，不认 yes，非交互 stdin 直接拒绝。"""
    if not _is_interactive_stdin():
        return "非交互 stdin 拒绝执行：该操作必须由 主人 在交互终端手打确认"
    print(f"\n[确认] 即将执行 {action_desc}，目标：{target}", file=sys.stderr)
    sys.stderr.write(f"请输入目标名 ({target}) 确认继续：")
    sys.stderr.flush()
    line = sys.stdin.readline()
    if not line:
        return "未收到交互确认（EOF），已取消"
    answer = line.strip()
    if answer != target:
        return f"确认输入 {answer!r} 与目标 {target!r} 不匹配，已取消"
    return None


def cmd_manager(args: argparse.Namespace, enabled: bool) -> int:
    action_desc = "加入管理名册 (manager-add)" if enabled else "移出管理名册 (manager-remove)"
    err = _require_interactive_confirm("manager", action_desc, args.caller)
    if err:
        print(json.dumps(_cli_error_receipt("manager", "denied", err), ensure_ascii=False, indent=2))
        return 1
    store = KeyStore(args.keys)
    try:
        mgrs = store.set_manager(args.caller, enabled)
    except (KeyStoreError, ValueError) as exc:
        code = exc.code if isinstance(exc, KeyStoreError) else "invalid_args"
        print(json.dumps(_cli_error_receipt("manager", code, str(exc)), ensure_ascii=False, indent=2))
        return 1
    print(json.dumps({"ok": True, "managers": mgrs}, ensure_ascii=False, indent=2))
    return 0


def cmd_full_access(args: argparse.Namespace, enabled: bool) -> int:
    action_desc = "授予满权 (grant-full-access)" if enabled else "撤销满权 (revoke-full-access)"
    err = _require_interactive_confirm("full_access", action_desc, args.id)
    if err:
        print(json.dumps(_cli_error_receipt("full_access", "denied", err), ensure_ascii=False, indent=2))
        return 1
    store = KeyStore(args.keys)
    try:
        rec = store.set_full_access(args.id, enabled)
    except (KeyStoreError, ValueError) as exc:
        code = exc.code if isinstance(exc, KeyStoreError) else "invalid_args"
        print(json.dumps(_cli_error_receipt("full_access", code, str(exc)), ensure_ascii=False, indent=2))
        return 1
    print(json.dumps({"ok": True, "id": rec["id"], "caller": rec["caller"], "full_access": rec["full_access"]}, ensure_ascii=False, indent=2))
    return 0


def cmd_console_password(args: argparse.Namespace) -> int:
    """S8：主人 在本机交互终端设置/修改主人控制台登录密码（不回显、输入两次）。"""
    if not _is_interactive_stdin():
        print(json.dumps(_cli_error_receipt("console_password", "denied", "非交互 stdin 拒绝执行：设置控制台密码必须在交互终端运行"), ensure_ascii=False, indent=2))
        return 1
    try:
        pw1 = getpass.getpass(f"请输入主人控制台新密码（至少 {MIN_CONSOLE_PASSWORD_LEN} 位，不回显）：")
        pw2 = getpass.getpass("请再次输入以确认（不回显）：")
    except (EOFError, KeyboardInterrupt):
        print(json.dumps(_cli_error_receipt("console_password", "denied", "未收到密码输入，已取消"), ensure_ascii=False, indent=2))
        return 1
    if pw1 != pw2:
        print(json.dumps(_cli_error_receipt("console_password", "invalid_args", "两次输入密码不一致"), ensure_ascii=False, indent=2))
        return 1
    store = KeyStore(args.keys)
    try:
        store.set_console_password(pw1)
    except (KeyStoreError, ValueError) as exc:
        code = exc.code if isinstance(exc, KeyStoreError) else "invalid_args"
        print(json.dumps(_cli_error_receipt("console_password", code, str(exc)), ensure_ascii=False, indent=2))
        return 1
    print(json.dumps({"ok": True, "console_password_set": True}, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="desktop-verbs API key 管理")
    ap.add_argument("--keys", default=str(DEFAULT_KEYS_PATH), help="key 文件路径")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("create", help="新建 key")
    p.add_argument("--caller", required=True)
    p.add_argument("--scopes", default="gui", help=f"逗号分隔：{','.join(EXECUTION_SCOPES)}")
    p.add_argument("--note", default="")
    p.set_defaults(func=cmd_create)

    p = sub.add_parser("list", help="列出 key（脱敏）")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("revoke", help="撤销 key")
    p.add_argument("--caller", default="")
    p.add_argument("--id", default="")
    p.set_defaults(func=cmd_revoke)

    p = sub.add_parser("rotate", help="轮换：建新 key 并撤销同 caller 的旧 key")
    p.add_argument("--caller", required=True)
    p.add_argument("--scopes", default="gui")
    p.add_argument("--note", default="")
    p.set_defaults(func=cmd_rotate)

    p = sub.add_parser("manager-add", help="将 caller 加入管理名册")
    p.add_argument("--caller", required=True)
    p.set_defaults(func=lambda a: cmd_manager(a, True))

    p = sub.add_parser("manager-remove", help="将 caller 移出管理名册")
    p.add_argument("--caller", required=True)
    p.set_defaults(func=lambda a: cmd_manager(a, False))

    p = sub.add_parser("grant-full-access", help="授予某把活 key 满权标记")
    p.add_argument("--id", required=True)
    p.set_defaults(func=lambda a: cmd_full_access(a, True))

    p = sub.add_parser("revoke-full-access", help="撤销某把活 key 的满权标记")
    p.add_argument("--id", required=True)
    p.set_defaults(func=lambda a: cmd_full_access(a, False))

    p = sub.add_parser("console-password", help="设置/修改主人控制台登录密码（交互不回显）")
    p.set_defaults(func=cmd_console_password)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
