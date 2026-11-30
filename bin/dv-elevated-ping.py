#!/usr/bin/env python3
"""探一下提权 helper 在不在、是不是真的提权（只读，不改任何东西）。

    python bin/dv-elevated-ping.py
    python bin/dv-elevated-ping.py --json

退出码：0 = helper 在线且已提权；1 = helper 在线但没提权；2 = helper 不在线。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dv.elevation import ElevatedClient, PipeError  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="提权 helper 连通性检查")
    ap.add_argument("--pipe", default=None, help="pipe 名（默认 \\\\.\\pipe\\dv-elevated）")
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    args = ap.parse_args(argv)

    client = ElevatedClient(args.pipe) if args.pipe else ElevatedClient()
    try:
        info = client.ping()
    except PipeError as exc:
        if args.json:
            print(json.dumps({"ok": False, "status": "unavailable", "reason": exc.reason, "message": exc.message},
                             ensure_ascii=False))
        else:
            print(f"helper 不在线：{exc.message}")
            print("  安装：powershell -ExecutionPolicy Bypass -File bin\\dv-elevated-install.ps1")
        return 2

    if args.json:
        print(json.dumps(info, ensure_ascii=False))
    else:
        print(f"helper 在线：pid={info.get('pid')} session={info.get('session_id')} "
              f"elevated={info.get('elevated')} user={info.get('user')}")
        print(f"  jobs={info.get('jobs')} accepted={info.get('accepted')} denied={info.get('denied')} "
              f"uptime={info.get('uptime_s')}s")
        if not info.get("elevated"):
            print("  ⚠ helper 在跑但没提权：计划任务没用 /RL HIGHEST 或没被管理员启动")
    return 0 if info.get("elevated") else 1


if __name__ == "__main__":
    raise SystemExit(main())
