#!/usr/bin/env python3
"""生成/复原 F1 靶子用的哑文件。

内容里嵌文件名的哈希，这样拖拽、改名、覆盖都能在测试里验证到"动的到底是哪个文件"。

用法:
    python fixtures/make_fixtures.py          # 生成（已存在则覆盖回原始内容）
    python fixtures/make_fixtures.py --clean  # 只删除本脚本生成的文件
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
NAMES = ["rename-me.txt", "drag-me.txt", "checkbox-target.txt", "scroll-anchor.txt"]


def content_for(name: str) -> str:
    digest = hashlib.sha256(f"desktop-verbs/fixtures/{name}".encode()).hexdigest()[:16]
    return f"desktop-verbs fixture\nname={name}\nfingerprint={digest}\n"


def main() -> int:
    clean = "--clean" in sys.argv
    for name in NAMES:
        path = HERE / name
        if clean:
            if path.exists():
                path.unlink()
                print(f"removed {name}")
            continue
        path.write_text(content_for(name), encoding="utf-8", newline="\n")
        print(f"wrote {name} ({path.stat().st_size} bytes)")
    if not clean:
        print("\nF1 靶子就绪。测试结束后可用 --clean 复原。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
