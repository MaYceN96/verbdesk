#!/usr/bin/env python3
"""dv 命令行：在本机直接驱动适配层（不经过 MCP）。

用法::

    python tools/dv.py verbs                 # 列动词（按组）
    python tools/dv.py health                # provider 健康
    python tools/dv.py snapshot --app explorer.exe
    python tools/dv.py call find app=explorer.exe name=刷新
    python tools/dv.py call click ref=R1a2b3c
    python tools/dv.py serve                 # 起 stdio MCP 入口（给云 agent 用）

所有输出都是 JSON，便于管道处理。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dv.app import App  # noqa: E402
from dv.registry import load_registry  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def _app() -> App:
    cfg = ROOT / "config.json"
    if cfg.exists():
        return App.from_config(cfg)
    return App.from_config(ROOT / "config.example.json")


def _kv(pairs: list[str]) -> dict:
    out: dict = {}
    for pair in pairs:
        if "=" not in pair:
            raise SystemExit(f"参数格式应为 k=v：{pair!r}")
        k, v = pair.split("=", 1)
        if v.lower() in ("true", "false"):
            out[k] = v.lower() == "true"
        elif v.isdigit():
            out[k] = int(v)
        else:
            out[k] = v
    return out


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0

    cmd, rest = argv[0], argv[1:]

    if cmd == "verbs":
        reg = load_registry()
        for group, n in reg.groups().items():
            print(f"{group:10s} {n:3d}")
        print(f"{'total':10s} {len(reg):3d}")
        return 0

    if cmd == "serve":
        # 入口层：stdio MCP，两个工具（dv / dv_verbs）
        from dv.entry import mcp as entry_mcp

        return entry_mcp.main()

    app = _app()

    if cmd == "health":
        print(json.dumps(app.health(), ensure_ascii=False, indent=2, default=str))
        return 0

    if cmd == "describe":
        print(json.dumps(app.describe(), ensure_ascii=False, indent=2))
        return 0

    if cmd == "snapshot":
        args = _kv(rest)
        print(json.dumps(app.call("snapshot", **args), ensure_ascii=False, indent=2, default=str))
        return 0

    if cmd == "call":
        if not rest:
            raise SystemExit("用法：dv.py call <verb> [k=v ...]")
        verb, pairs = rest[0], rest[1:]
        result = app.call(verb, **_kv(pairs))
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0 if result.get("ok") else 1

    raise SystemExit(f"未知子命令 {cmd!r}")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
