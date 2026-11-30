"""CLI 型 provider 的公共底座：跑子进程、解析 JSON 信封、把失败转成 ProviderResult。

ad 与 cua 的 CLI 都把结果包在一个信封里：
    {"version": "...", "ok": true, "command": "...", "data": {...}}
本模块只负责取到 data；具体命令行的拼装在各自的 provider 里。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence

from ..provider import ProviderResult

# 没有控制台的父进程（守护进程 / MCP 聚合器）拉起控制台 exe 时，Windows 会给子进程
# 新分配一个控制台 —— Win11 下由 WindowsTerminal 承接，于是每次调用都弹一个窗口并抢焦点。
# CREATE_NO_WINDOW 让子进程不分配控制台窗口（实测 GetConsoleWindow()=0）。
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0


class CliError(RuntimeError):
    def __init__(self, message: str, stdout: str = "", stderr: str = "", rc: int = -1) -> None:
        super().__init__(message)
        self.stdout = stdout
        self.stderr = stderr
        self.rc = rc


class CliProvider:
    """子类需实现 capabilities / call / ref_fields。"""

    name: str = "cli"
    ref_fields_: tuple[str, ...] = ("ref",)

    def __init__(self, exe: str | Path, timeout_s: float = 60.0) -> None:
        self.exe = Path(exe)
        self.timeout_s = timeout_s

    # ---------- 子进程 ----------
    def _require_exe(self) -> Path:
        if not self.exe.exists():
            raise CliError(f"provider 可执行文件不存在：{self.exe}（先跑 tools/fetch_vendor.py）")
        return self.exe

    def run_raw(self, argv: Sequence[str], timeout_s: float | None = None) -> str:
        exe = self._require_exe()
        cmd = [str(exe), *argv]
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s or self.timeout_s,
                creationflags=_NO_WINDOW,
            )
        except subprocess.TimeoutExpired as exc:
            raise CliError(f"{self.name} 超时（{timeout_s or self.timeout_s}s）：{' '.join(argv[:3])}…") from exc
        if proc.returncode != 0:
            # ad 会用非 0 退出码返回**结构化错误**（ok:false + error.code），
            # 这类必须交给 _envelope 映射，不能当成传输失败丢掉。
            out = (proc.stdout or "").strip()
            if out.startswith("{"):
                return proc.stdout
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()[:1]
            raise CliError(
                f"{self.name} 退出码 {proc.returncode}：{' '.join(argv[:3])}… {detail[0][:200] if detail else ''}",
                stdout=proc.stdout,
                stderr=proc.stderr,
                rc=proc.returncode,
            )
        return proc.stdout

    def run_json(self, argv: Sequence[str], timeout_s: float | None = None) -> dict[str, Any]:
        """跑命令并解析信封；``ok: false`` 的原样返回（由调用方判断）。"""
        out = self.run_raw(argv, timeout_s).strip()
        if not out:
            return {"ok": True, "data": {}}
        try:
            payload = json.loads(out)
        except json.JSONDecodeError as exc:
            raise CliError(f"{self.name} 返回的不是 JSON：{out[:300]!r}") from exc
        if not isinstance(payload, dict):
            return {"ok": True, "data": payload}
        return payload

    # ---------- 错误归一 ----------
    @staticmethod
    def _fail_from(payload: dict[str, Any]) -> ProviderResult:
        err = payload.get("error") or payload.get("message") or json.dumps(payload, ensure_ascii=False)[:400]
        if isinstance(err, dict):
            # code 要保留：POLICY_DENIED 这类信息只在 code 里，映射表靠它认
            code = err.get("code")
            msg = err.get("message")
            text = f"{code}: {msg}" if code and msg else str(code or msg or err)
            # suggestion 也要带上：close-app 的 "The target application may be busy or
            # unresponsive" 是调用方唯一的下一步线索，丢掉它等于让上游白说
            suggestion = err.get("suggestion")
            if suggestion and str(suggestion) not in text:
                text = f"{text} — {suggestion}"
            retryable = err.get("retryable")
        else:
            text = str(err)
            retryable = payload.get("retryable")
        return ProviderResult.fail(text, retryable if isinstance(retryable, bool) else None)

    def _envelope(self, payload: dict[str, Any]) -> ProviderResult:
        if payload.get("ok") is False:
            return self._fail_from(payload)
        data = payload.get("data", payload)
        return ProviderResult(ok=True, data=data if isinstance(data, dict) else {"value": data})

    # ---------- 子类接口默认值 ----------
    def ref_fields(self) -> tuple[str, ...]:
        return self.ref_fields_

    @staticmethod
    def which(name: str) -> str | None:
        return shutil.which(name)
