r"""提权 helper 的传输层：本地 named pipe + ACL，gateway 侧客户端（ADR-002 §4）。

架构
----
    gateway（普通权限，Session 1）
      └── ElevatedClient ── named pipe ──▶ elevated_helper（管理员，Session 1）
                                            └── ShellService(elevated=True, Job Object)

- gateway 自己**不提权**：它出问题不等于管理员失守。
- helper 只监听 ``\\.\pipe\dv-elevated``，不监听任何 TCP 端口。
- pipe 的 DACL 只给 SYSTEM / Administrators / 当前用户；显式把强制完整性标签
  设成 Medium（``S:(ML;;NW;;;ME)``），否则普通权限的 gateway 会被 UIPI 挡在门外
  （高完整性进程创建的对象默认标签是 High，中等完整性进程写不进去）。
- 协议：4 字节小端长度前缀 + JSON。一次请求一条连接，helper 端一条一线程。
- 提权调用全部写审计日志（caller / 命令 / 时间 / exit code / 客户端 PID）。
"""
from __future__ import annotations

import ctypes
import json
import os
import struct
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
IS_WIN = os.name == "nt"

PIPE_NAME = r"\\.\pipe\dv-elevated"
PROTOCOL_VERSION = 1
AUDIT_PATH = ROOT / ".state" / "audit-elevated.jsonl"
MAX_FRAME = 8 * 1024 * 1024

# Win32 常量
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
ERROR_FILE_NOT_FOUND = 2
ERROR_PIPE_BUSY = 231
ERROR_PIPE_CONNECTED = 535
PIPE_ACCESS_DUPLEX = 0x00000003
PIPE_TYPE_BYTE = 0x00000000
PIPE_READMODE_BYTE = 0x00000000
PIPE_WAIT = 0x00000000
PIPE_UNLIMITED_INSTANCES = 255
SDDL_REVISION_1 = 1
TOKEN_QUERY = 0x0008
TOKEN_USER_CLASS = 1
TOKEN_ELEVATION_CLASS = 20

if IS_WIN:  # pragma: no branch
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _adv = ctypes.WinDLL("advapi32", use_last_error=True)
    _HANDLE = wintypes.HANDLE
    _INVALID_HANDLE = ctypes.c_void_p(-1).value

    class SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    class TOKEN_USER(ctypes.Structure):
        _fields_ = [("User", ctypes.c_void_p)]  # SID_AND_ATTRIBUTES；这里只用前 8 字节里的 SID 指针

    class SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    _k32.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, _HANDLE)
    _k32.CreateFileW.restype = _HANDLE
    _k32.WaitNamedPipeW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD)
    _k32.WaitNamedPipeW.restype = wintypes.BOOL
    _k32.CreateNamedPipeW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(SECURITY_ATTRIBUTES),
    )
    _k32.CreateNamedPipeW.restype = _HANDLE
    _k32.ConnectNamedPipe.argtypes = (_HANDLE, ctypes.c_void_p)
    _k32.ConnectNamedPipe.restype = wintypes.BOOL
    _k32.DisconnectNamedPipe.argtypes = (_HANDLE,)
    _k32.DisconnectNamedPipe.restype = wintypes.BOOL
    _k32.ReadFile.argtypes = (_HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p)
    _k32.ReadFile.restype = wintypes.BOOL
    _k32.WriteFile.argtypes = (_HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p)
    _k32.WriteFile.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = (_HANDLE,)
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.FlushFileBuffers.argtypes = (_HANDLE,)
    _k32.FlushFileBuffers.restype = wintypes.BOOL
    _k32.CancelIoEx.argtypes = (_HANDLE, ctypes.c_void_p)
    _k32.CancelIoEx.restype = wintypes.BOOL
    _k32.GetNamedPipeClientProcessId.argtypes = (_HANDLE, ctypes.POINTER(wintypes.ULONG))
    _k32.GetNamedPipeClientProcessId.restype = wintypes.BOOL
    _k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _k32.OpenProcess.restype = _HANDLE
    _k32.QueryFullProcessImageNameW.argtypes = (_HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    _k32.QueryFullProcessImageNameW.restype = wintypes.BOOL

    _adv.OpenProcessToken.argtypes = (_HANDLE, wintypes.DWORD, ctypes.POINTER(_HANDLE))
    _adv.OpenProcessToken.restype = wintypes.BOOL
    _adv.GetTokenInformation.argtypes = (_HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
    _adv.GetTokenInformation.restype = wintypes.BOOL
    _adv.ConvertSidToStringSidW.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR))
    _adv.ConvertSidToStringSidW.restype = wintypes.BOOL
    _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.ULONG),
    )
    _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    _k32.LocalFree.argtypes = (ctypes.c_void_p,)
    _k32.LocalFree.restype = ctypes.c_void_p


class PipeError(RuntimeError):
    """helper 不可用 / 超时 / 协议错误。``reason`` 用于回执里的 error.code。"""

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        self.message = message or reason
        super().__init__(f"{reason}: {self.message}" if message else reason)


# ── 本机 token 信息 ─────────────────────────────────────────────────────


def _process_token(pid: int | None = None) -> Any:
    """拿进程 token 句柄（pid=None 表示自己）。调用方负责 CloseHandle。"""
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    if pid is None:
        _k32.GetCurrentProcess.restype = _HANDLE
        handle = _k32.GetCurrentProcess()
    else:
        handle = _k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle or handle == _INVALID_HANDLE:
            raise OSError(ctypes.get_last_error(), f"OpenProcess({pid}) 失败")
    token = _HANDLE()
    if not _adv.OpenProcessToken(handle, TOKEN_QUERY, ctypes.byref(token)):
        err = ctypes.get_last_error()
        if pid is not None:
            _k32.CloseHandle(handle)
        raise OSError(err, "OpenProcessToken 失败")
    if pid is not None:
        _k32.CloseHandle(handle)
    return token


def _token_sid_string(token: Any) -> str:
    size = wintypes.DWORD(0)
    _adv.GetTokenInformation(token, TOKEN_USER_CLASS, None, 0, ctypes.byref(size))
    buf = ctypes.create_string_buffer(size.value)
    if not _adv.GetTokenInformation(token, TOKEN_USER_CLASS, buf, size, ctypes.byref(size)):
        raise OSError(ctypes.get_last_error(), "GetTokenInformation(TokenUser) 失败")
    sid_ptr = ctypes.cast(buf, ctypes.POINTER(SID_AND_ATTRIBUTES))[0].Sid
    out = wintypes.LPWSTR()
    if not _adv.ConvertSidToStringSidW(sid_ptr, ctypes.byref(out)):
        raise OSError(ctypes.get_last_error(), "ConvertSidToStringSidW 失败")
    try:
        return ctypes.wstring_at(out)
    finally:
        _k32.LocalFree(out)


def current_user_sid() -> str:
    """当前用户的 SID 字符串（如 ``S-1-5-21-...``）。"""
    token = _process_token()
    try:
        return _token_sid_string(token)
    finally:
        _k32.CloseHandle(token)


def process_sid(pid: int) -> str:
    token = _process_token(pid)
    try:
        return _token_sid_string(token)
    finally:
        _k32.CloseHandle(token)


def process_image(pid: int) -> str:
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    h = _k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h or h == _INVALID_HANDLE:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if _k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        _k32.CloseHandle(h)


def is_elevated(pid: int | None = None) -> bool:
    """token 是否提权（TokenElevation）。"""
    token = _process_token(pid)
    try:
        value = wintypes.DWORD(0)
        size = wintypes.DWORD(ctypes.sizeof(value))
        if not _adv.GetTokenInformation(token, TOKEN_ELEVATION_CLASS, ctypes.byref(value), size, ctypes.byref(size)):
            return False
        return bool(value.value)
    finally:
        _k32.CloseHandle(token)


def pipe_sddl(sid: str | None = None) -> str:
    """pipe 的安全描述符：SYSTEM / Administrators / 本用户全权 + 中完整性标签。"""
    user = sid or current_user_sid()
    return (
        "D:(A;;GA;;;SY)(A;;GA;;;BA)"
        f"(A;;GA;;;{user})"
        "S:(ML;;NW;;;ME)"
    )


def make_security_attributes(sddl: str | None = None) -> tuple[Any, Any]:
    """构造 CreateNamedPipeW 用的 SECURITY_ATTRIBUTES。返回 (sa, sd) —— sd 必须保活。"""
    text = sddl or pipe_sddl()
    sd = ctypes.c_void_p()
    size = wintypes.ULONG(0)
    if not _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        text, SDDL_REVISION_1, ctypes.byref(sd), ctypes.byref(size)
    ):
        raise OSError(ctypes.get_last_error(), f"安全描述符无效：{text}")
    sa = SECURITY_ATTRIBUTES()
    sa.nLength = ctypes.sizeof(SECURITY_ATTRIBUTES)
    sa.lpSecurityDescriptor = sd
    sa.bInheritHandle = False
    return sa, sd


# ── 帧编解码 ────────────────────────────────────────────────────────────


def encode_frame(payload: dict[str, Any]) -> bytes:
    body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    if len(body) > MAX_FRAME:
        raise PipeError("payload_too_large", f"{len(body)} bytes")
    return struct.pack("<I", len(body)) + body


def _read_exact(handle: int, n: int) -> bytes:
    buf = ctypes.create_string_buffer(n)
    got = wintypes.DWORD(0)
    view = memoryview(buf).cast("B")
    offset = 0
    while offset < n:
        ptr = ctypes.byref(buf, offset)
        if not _k32.ReadFile(handle, ptr, n - offset, ctypes.byref(got), None):
            err = ctypes.get_last_error()
            raise PipeError("pipe_read_failed", f"ReadFile err={err}")
        if got.value == 0:
            raise PipeError("pipe_closed", "对端关闭")
        offset += got.value
    del view
    return buf.raw[:n]


def read_frame(handle: int) -> dict[str, Any]:
    head = _read_exact(handle, 4)
    (n,) = struct.unpack("<I", head)
    if n > MAX_FRAME:
        raise PipeError("frame_too_large", str(n))
    body = _read_exact(handle, n) if n else b"{}"
    try:
        return json.loads(body.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise PipeError("bad_json", str(exc)) from exc


def write_frame(handle: int, payload: dict[str, Any]) -> None:
    data = encode_frame(payload)
    written = wintypes.DWORD(0)
    offset = 0
    while offset < len(data):
        chunk = data[offset:]
        buf = ctypes.create_string_buffer(chunk, len(chunk))
        if not _k32.WriteFile(handle, buf, len(chunk), ctypes.byref(written), None):
            raise PipeError("pipe_write_failed", f"WriteFile err={ctypes.get_last_error()}")
        offset += written.value


# ── 客户端（gateway 侧） ────────────────────────────────────────────────


class ElevatedClient:
    """向提权 helper 转发请求。helper 不在线时快速失败，不让上游硬等。"""

    def __init__(
        self,
        pipe_name: str = PIPE_NAME,
        default_timeout: float = 30.0,
        audit: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.pipe_name = pipe_name
        self.default_timeout = default_timeout
        self.audit = audit

    # ---- 连接 ----
    def _open(self, timeout: float) -> int:
        deadline = time.monotonic() + max(0.05, timeout)
        while True:
            handle = _k32.CreateFileW(self.pipe_name, GENERIC_READ | GENERIC_WRITE, 0, None, OPEN_EXISTING, 0, None)
            if handle and handle != _INVALID_HANDLE:
                return handle
            err = ctypes.get_last_error()
            if err == ERROR_PIPE_BUSY:
                wait_ms = int(max(10, min(500, (deadline - time.monotonic()) * 1000)))
                if not _k32.WaitNamedPipeW(self.pipe_name, wait_ms):
                    raise PipeError("unavailable", "helper 忙或未启动（WaitNamedPipe 超时）")
                continue
            if err in (ERROR_FILE_NOT_FOUND, 5):
                raise PipeError("unavailable", "提权 helper 未运行（计划任务未安装/已退出）")
            raise PipeError("unavailable", f"CreateFile err={err}")

    def available(self) -> bool:
        try:
            h = self._open(0.2)
        except PipeError:
            return False
        _k32.CloseHandle(h)
        return True

    # ---- 请求 ----
    def call(self, payload: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
        if not IS_WIN:
            raise PipeError("unsupported", "提权 helper 只在 Windows 上可用")
        tmo = float(timeout if timeout is not None else self.default_timeout)
        payload = dict(payload)
        payload.setdefault("protocol", PROTOCOL_VERSION)
        handle = self._open(min(2.0, tmo))

        result: dict[str, Any] = {}
        done = threading.Event()

        def _worker() -> None:
            try:
                write_frame(handle, payload)
                result["response"] = read_frame(handle)
            except Exception as exc:  # noqa: BLE001 - 归一到 PipeError
                result["error"] = exc
            finally:
                done.set()

        t = threading.Thread(target=_worker, name="elev-pipe-call", daemon=True)
        t.start()
        if not done.wait(tmo):
            _k32.CancelIoEx(handle, None)
            _k32.CloseHandle(handle)
            self._audit({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "caller": payload.get("caller"), "op": payload.get("op"), "command": payload.get("command"), "status": "timeout", "timeout_s": tmo})
            raise PipeError("timeout", f"helper 在 {tmo:.0f}s 内无响应")
        _k32.CloseHandle(handle)

        err = result.get("error")
        if err is not None:
            if isinstance(err, PipeError):
                raise err
            raise PipeError("unavailable", str(err))
        response = result.get("response") or {}
        if not isinstance(response, dict):
            raise PipeError("bad_response", "helper 回复不是对象")
        return response

    def _audit(self, record: dict[str, Any]) -> None:
        if self.audit is not None:
            try:
                self.audit(record)
            except Exception:  # noqa: BLE001
                pass

    # ---- 便捷封装 ----
    def ping(self, timeout: float = 3.0) -> dict[str, Any]:
        return self.call({"op": "ping", "caller": "gateway"}, timeout=timeout)

    def health(self) -> dict[str, Any]:
        try:
            info = self.ping()
        except PipeError as exc:
            return {"ok": False, "status": "unavailable", "reason": exc.reason, "detail": exc.message}
        return {"ok": bool(info.get("ok")), "status": "ok" if info.get("ok") else "not_elevated", **info}

    def run(self, *, caller: str, command: str, cwd: str | None = None, timeout_s: float | None = None,
            wait_s: float | None = None, stdin: str | None = None, env: dict[str, str] | None = None,
            max_chars: int | None = None, label: str = "", expected_exit_code: int | None = None) -> dict[str, Any]:
        payload = {
            "op": "run",
            "caller": caller,
            "command": command,
            "cwd": cwd,
            "timeout_s": timeout_s,
            "wait_s": wait_s,
            "stdin": stdin,
            "env": env or {},
            "max_chars": max_chars,
            "label": label,
            "expected_exit_code": expected_exit_code,
        }
        # 同步等待要覆盖命令执行上限；异步则立刻回
        tmo = min(300.0, (float(wait_s) if wait_s else float(timeout_s or 20.0)) + 15.0)
        return self.call(payload, timeout=tmo)

    def start(self, *, caller: str, command: str, cwd: str | None = None, timeout_s: float | None = None,
              stdin: str | None = None, env: dict[str, str] | None = None, label: str = "") -> dict[str, Any]:
        return self.call({
            "op": "start",
            "caller": caller,
            "command": command,
            "cwd": cwd,
            "timeout_s": timeout_s,
            "stdin": stdin,
            "env": env or {},
            "label": label,
        }, timeout=15.0)

    def status(self, *, caller: str, job_id: str, max_chars: int | None = None) -> dict[str, Any]:
        return self.call({"op": "status", "caller": caller, "job_id": job_id, "max_chars": max_chars}, timeout=15.0)

    def kill(self, *, caller: str, job_id: str) -> dict[str, Any]:
        return self.call({"op": "kill", "caller": caller, "job_id": job_id}, timeout=15.0)

    def jobs(self, *, caller: str) -> dict[str, Any]:
        return self.call({"op": "jobs", "caller": caller}, timeout=15.0)


def audit_writer(path: str | Path = AUDIT_PATH) -> Callable[[dict[str, Any]], None]:
    """提权审计日志（JSONL）。helper 与 gateway 各写各的文件。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    lock = threading.Lock()

    def _write(record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False, default=str)
        with lock, p.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    return _write
