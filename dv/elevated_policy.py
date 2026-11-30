"""Policy shared by elevated broker and gateway-side broker client."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

FORBIDDEN_ENV = frozenset({
    "PATH", "PATHEXT", "COMSPEC", "PYTHONPATH", "PYTHONHOME", "CLASSPATH",
    "RUBYLIB", "PERL5LIB", "NODE_PATH", "GEM_PATH",
})


def safe_environment(extra: dict[str, Any] | None = None) -> dict[str, str]:
    """Build a small fixed environment; caller cannot replace resolution variables."""
    keep = {"SystemRoot", "SystemDrive", "TEMP", "TMP", "USERNAME", "USERPROFILE"}
    result = {k: os.environ[k] for k in keep if os.environ.get(k)}
    for key, value in (extra or {}).items():
        name = str(key).upper()
        if name in FORBIDDEN_ENV:
            raise ValueError(f"禁止覆盖 elevated 环境变量：{key}")
        raise ValueError(f"elevated 环境变量未在白名单中：{key}")
    return result


def validate_cwd(cwd: str | None) -> str:
    path = Path(cwd or os.environ.get("USERPROFILE") or Path.home()).expanduser()
    if not path.is_dir():
        raise ValueError(f"cwd 不存在或不是目录：{path}")
    if str(path).startswith("\\\\"):
        raise ValueError("elevated cwd 禁止 UNC 路径")
    temp_roots = {str(Path(os.environ.get(k, "")).resolve()).lower() for k in ("TEMP", "TMP") if os.environ.get(k)}
    if str(path.resolve()).lower() in temp_roots:
        raise ValueError("elevated cwd 禁止临时目录")
    return str(path)


def safe_command(command: str | list[str]) -> str | list[str]:
    """For string commands, return an argv using the system cmd, never PATH lookup."""
    if not command:
        raise ValueError("command 不能为空")
    if isinstance(command, list):
        if not all(isinstance(x, str) for x in command):
            raise ValueError("argv 必须全是字符串")
        return command
    if not isinstance(command, str):
        raise ValueError("command 必须是字符串或 argv 数组")
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    return [str(Path(system_root) / "System32" / "cmd.exe"), "/d", "/s", "/c", command]
